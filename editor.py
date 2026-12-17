import asyncio
import json
import math
import os
import re
import shutil
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from PIL import Image, ImageDraw, ImageFont, features

import config


@dataclass
class VideoInfo:
    """ভিডিও ফাইলের বিস্তারিত তথ্য সংরক্ষণের ক্লাস"""
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    size_bytes: int


def format_bytes(num_bytes: float) -> str:
    """বাইটকে MB বা GB ফরম্যাটে রূপান্তর করে"""
    if num_bytes < 0:
        num_bytes = 0
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.1f} MB"


def format_duration(seconds: float) -> str:
    """সেকেন্ডকে সহজে পাঠযোগ্য সময় (যেমন 01m 25s বা 1h 05m 10s) ফরম্যাটে রূপান্তর করে"""
    if seconds is None or seconds < 0 or math.isinf(seconds) or math.isnan(seconds):
        return "হিসাব হচ্ছে..."
    total_sec = int(round(seconds))
    hours, remainder = divmod(total_sec, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}h {minutes:02d}m {secs:02d}s"
    return f"{minutes:02d}m {secs:02d}s"


def make_progress_bar(percent: float, length: int = 14) -> str:
    """টেক্সট-ভিত্তিক প্রোগ্রেস বার তৈরি করে"""
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * length))
    return "█" * filled + "░" * (length - filled)


async def check_system_capabilities() -> dict:
    """
    FFmpeg, ffprobe এবং বাংলা যুক্তবর্ণ রেন্ডারিংয়ের জন্য libraqm / harfbuzz সাপোর্ট আছে কিনা পরীক্ষা করে।
    """
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    raqm_supported = bool(features.check("raqm"))

    ffmpeg_harfbuzz = False
    if ffmpeg_path:
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_path, "-version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            version_text = out.decode("utf-8", errors="ignore")
            ffmpeg_harfbuzz = (
                "--enable-libharfbuzz" in version_text
                or "--enable-libfribidi" in version_text
            )
        except Exception:
            ffmpeg_harfbuzz = False

    return {
        "ffmpeg": bool(ffmpeg_path),
        "ffprobe": bool(ffprobe_path),
        "raqm": raqm_supported,
        "ffmpeg_harfbuzz": ffmpeg_harfbuzz,
        "left_overlay": os.path.isfile(config.LEFT_OVERLAY_PATH),
        "right_overlay": os.path.isfile(config.RIGHT_OVERLAY_PATH),
        "font": os.path.isfile(config.FONT_PATH),
    }


async def probe_video(file_path: str) -> VideoInfo:
    """
    ffprobe ব্যবহার করে ভিডিওর আসল দৈর্ঘ্য, রেজোলিউশন, FPS এবং অডিও আছে কিনা তা বের করে।
    """
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        file_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="ignore")
        raise RuntimeError(f"ffprobe ব্যর্থ হয়েছে: {err}")

    data = json.loads(stdout.decode("utf-8", errors="ignore"))
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if not video_stream:
        raise RuntimeError("ফাইলটিতে কোনো ভিডিও স্ট্রিম পাওয়া যায়নি।")

    width = int(video_stream.get("width", 1920))
    height = int(video_stream.get("height", 1080))

    # FPS বের করা (যেমন "30000/1001" বা "30/1")
    fps = 30.0
    r_frame_rate = video_stream.get("r_frame_rate", "30/1")
    if "/" in r_frame_rate:
        num, den = r_frame_rate.split("/", 1)
        try:
            if float(den) > 0:
                fps = float(num) / float(den)
        except ValueError:
            fps = 30.0

    # ভিডিওর দৈর্ঘ্য (সেকেন্ডে)
    duration = 0.0
    if fmt.get("duration"):
        duration = float(fmt["duration"])
    elif video_stream.get("duration"):
        duration = float(video_stream["duration"])

    size_bytes = os.path.getsize(file_path)

    return VideoInfo(
        duration=duration,
        width=width,
        height=height,
        fps=fps,
        has_audio=audio_stream is not None,
        size_bytes=size_bytes,
    )


async def probe_audio(file_path: str) -> float:
    """
    ffprobe ব্যবহার করে অডিও ফাইলটি বৈধ কিনা যাচাই করে এবং দৈর্ঘ্য (সেকেন্ডে) ফেরত দেয়।
    """
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        file_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="ignore")
        raise RuntimeError(f"অডিও পরীক্ষা ব্যর্থ হয়েছে: {err}")

    data = json.loads(stdout.decode("utf-8", errors="ignore"))
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not audio_stream:
        raise RuntimeError("ফাইলটিতে কোনো অডিও স্ট্রিম পাওয়া যায়নি।")

    duration = 0.0
    if fmt.get("duration"):
        duration = float(fmt["duration"])
    elif audio_stream.get("duration"):
        duration = float(audio_stream["duration"])
    return duration


async def normalize_bgm_audio(src_path: str, dest_m4a_path: str) -> float:
    """
    আপলোড করা ব্যাকগ্রাউন্ড মিউজিককে স্ট্যান্ডার্ড লাউডনেসে (-16 LUFS) নিয়ে আসে,
    শুরু ও শেষের নীরবতা ছাটে এবং ৪৮kHz স্টেরিও M4A হিসেবে সেভ করে যাতে লুপ নিখুঁত হয়।
    """
    dur = await probe_audio(src_path)
    cmd = [
        "ffmpeg",
        "-y",
        "-i", src_path,
        "-vn",
        "-af", (
            "aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            "silenceremove=start_periods=1:start_duration=0.05:start_threshold=-55dB,"
            "areverse,silenceremove=start_periods=1:start_duration=0.05:start_threshold=-55dB,areverse,"
            "loudnorm=I=-16:TP=-1.5:LRA=7"
        ),
        "-c:a", "aac",
        "-b:a", "128k",
        dest_m4a_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not os.path.isfile(dest_m4a_path):
        err = stderr.decode("utf-8", errors="ignore")
        raise RuntimeError(f"মিউজিক প্রসেসিং ব্যর্থ হয়েছে: {err[-300:]}")
    return await probe_audio(dest_m4a_path) or dur


def compute_video_geometry(src_w: int, src_h: int, canvas_size: int = 1080) -> tuple[int, int, int]:
    """
    ১:১ স্কয়ার ফ্রেমের (1080x1080) মাঝখানে মূল ভিডিও বসালে ভিডিওর সাইজ এবং
    উপরে ও নিচে কত পিক্সেল কালো ফাঁকা জায়গা থাকবে তা হিসাব করে।
    রিটার্ন করে: (scaled_w, scaled_h, top_bar_height)
    """
    if src_w <= 0 or src_h <= 0:
        return canvas_size, 608, 236

    scale = min(canvas_size / src_w, canvas_size / src_h)
    scaled_w = int(round(src_w * scale))
    scaled_h = int(round(src_h * scale))

    # libx264 এর জন্য প্রস্থ ও উচ্চতা অবশ্যই জোড় সংখ্যা (even number) হতে হবে
    scaled_w -= scaled_w % 2
    scaled_h -= scaled_h % 2

    top_bar_height = max(0, (canvas_size - scaled_h) // 2)
    return scaled_w, scaled_h, top_bar_height


def compute_fb_video_geometry(src_w: int, src_h: int, canvas_size: int = 1080) -> tuple[int, int, int]:
    """
    Facebook ১:১ স্কয়ার ফ্রেমের জন্য আপগ্রেডেড জিওমেট্রি:
    - মূল ১:১ আউটপুট ক্যানভাস সাইজ ঠিক রেখে ভেতরের ভিডিওকে সম্পূর্ণ চওড়া ও ~১৬% বড় করে দেখায়
    - উপরের বাংলা টেক্সট ও নিচের ওভারলের জন্য পর্যাপ্ত জায়গা (~১৭% উপরে/নিচে) রেখে দেয়
    """
    if src_w <= 0 or src_h <= 0:
        sh = int(round(canvas_size * 0.655)) // 2 * 2
        return canvas_size, sh, max(0, (canvas_size - sh) // 2)

    if src_w >= src_h:
        scaled_w = canvas_size - (canvas_size % 2)
        fit_h = canvas_size * (src_h / src_w)
        # ১৬:৯ বা ওয়াইড ভিডিওকে ফ্রেম অনুযায়ী আরও বড় করে (ক্যানভাসের ~৬৫.৫% উচ্চতা) দেখানো
        target_h = max(fit_h, canvas_size * 0.655)
        max_h = canvas_size * 0.72
        scaled_h = min(int(round(max_h)) // 2 * 2, int(round(target_h)) // 2 * 2)
        scaled_h = max(2, scaled_h)
        top_bar_height = max(0, (canvas_size - scaled_h) // 2)
        return scaled_w, scaled_h, top_bar_height

    # পোর্ট্রেট বা স্কয়ার ভিডিওর জন্য সর্বোচ্চ ৭৪% উচ্চতায় রেখে বড় করে দেখানো
    max_h = int(round(canvas_size * 0.74)) // 2 * 2
    scale = min(canvas_size / src_w, max_h / src_h)
    scaled_w = max(2, int(round(src_w * scale)) // 2 * 2)
    scaled_h = max(2, int(round(src_h * scale)) // 2 * 2)
    top_bar_height = max(0, (canvas_size - scaled_h) // 2)
    return scaled_w, scaled_h, top_bar_height


def compute_fb_video_geometry(src_w: int, src_h: int, canvas_size: int = 1080) -> tuple[int, int, int]:
    """
    Facebook ১:১ স্কয়ার ফ্রেমের জন্য আপগ্রেডেড জিওমেট্রি:
    - মূল ১:১ আউটপুট ক্যানভাস সাইজ ঠিক রেখে ভেতরের ভিডিওকে সম্পূর্ণ চওড়া ও ~১৬% বড় করে দেখায়
    - উপরের বাংলা টেক্সট ও নিচের ওভারলের জন্য পর্যাপ্ত জায়গা (~১৭% উপরে/নিচে) রেখে দেয়
    """
    if src_w <= 0 or src_h <= 0:
        sh = int(round(canvas_size * 0.655)) // 2 * 2
        return canvas_size, sh, max(0, (canvas_size - sh) // 2)

    if src_w >= src_h:
        scaled_w = canvas_size - (canvas_size % 2)
        fit_h = canvas_size * (src_h / src_w)
        # ১৬:৯ বা ওয়াইড ভিডিওকে ফ্রেম অনুযায়ী আরও বড় করে (ক্যানভাসের ~৬৫.৫% উচ্চতা) দেখানো
        target_h = max(fit_h, canvas_size * 0.655)
        max_h = canvas_size * 0.72
        scaled_h = min(int(round(max_h)) // 2 * 2, int(round(target_h)) // 2 * 2)
        scaled_h = max(2, scaled_h)
        top_bar_height = max(0, (canvas_size - scaled_h) // 2)
        return scaled_w, scaled_h, top_bar_height

    # পোর্ট্রেট বা স্কয়ার ভিডিওর জন্য সর্বোচ্চ ৭৪% উচ্চতায় রেখে বড় করে দেখানো
    max_h = int(round(canvas_size * 0.74)) // 2 * 2
    scale = min(canvas_size / src_w, max_h / src_h)
    scaled_w = max(2, int(round(src_w * scale)) // 2 * 2)
    scaled_h = max(2, int(round(src_h * scale)) // 2 * 2)
    top_bar_height = max(0, (canvas_size - scaled_h) // 2)
    return scaled_w, scaled_h, top_bar_height


def _wrap_text_to_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """টেক্সট বেশি বড় হলে স্বয়ংক্রিয়ভাবে সুন্দর লাইনে ভাগ করে"""
    lines: list[str] = []
    for raw_line in text.splitlines():
        words = raw_line.strip().split()
        if not words:
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines or [text]


def render_composite_overlay_png(
    title_lines: list[str],
    output_png: str,
    top_bar_height: int,
    left_overlay_path: Optional[str] = None,
    right_overlay_path: Optional[str] = None,
    canvas_size: int = 1080,
    font_path: str = config.FONT_PATH,
) -> bool:
    """
    সবগুলো ওভারলে (নিচের বাম PNG, নিচের ডান PNG এবং উপরের বাংলা টেক্সট)
    একসাথে একটি স্বচ্ছ 1080x1080 PNG লেয়ারে বসিয়ে নেয়।
    এতে FFmpeg-কে প্রতি ফ্রেমে ৩টি আলাদা ওভারলে প্রসেস করতে হয় না—স্পিড ৩-৪ গুণ বেড়ে যায়!
    """
    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    has_anything = False

    # ১. নিচের বাম ও ডান PNG ওভারলের লক্ষ্যমাত্রা উচ্চতা ক্যানভাস অনুপাত অনুযায়ী হিসাব করা
    ratio = canvas_size / 1080.0
    base_ov_h = int(round(config.OVERLAY_HEIGHT * ratio))
    max_ov_w = int(round(config.OVERLAY_MAX_WIDTH * ratio))
    overlay_h = base_ov_h
    if top_bar_height > 0:
        overlay_h = max(base_ov_h, top_bar_height + int(round(110 * ratio)))

    def _fit_overlay(img_path: str) -> Optional[Image.Image]:
        if not img_path or not os.path.isfile(img_path):
            return None
        with Image.open(img_path) as ov:
            ov_rgba = ov.convert("RGBA")
            w, h = ov_rgba.size
            if w <= 0 or h <= 0:
                return None
            scale = min(overlay_h / h, max_ov_w / w)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            return ov_rgba.resize((new_w, new_h), Image.Resampling.BILINEAR)

    # নিচের বাম কোণায় left_overlay.png বসানো
    if left_overlay_path:
        left_img = _fit_overlay(left_overlay_path)
        if left_img is not None:
            canvas.paste(left_img, (0, canvas_size - left_img.height), left_img)
            has_anything = True

    # নিচের ডান কোণায় right_overlay.png বসানো
    if right_overlay_path:
        right_img = _fit_overlay(right_overlay_path)
        if right_img is not None:
            canvas.paste(
                right_img,
                (canvas_size - right_img.width, canvas_size - right_img.height),
                right_img,
            )
            has_anything = True

    # ২. উপরের কালো অংশে বাংলা টেক্সট বসানো (libraqm দিয়ে যুক্তবর্ণ অক্ষুণ্ণ রেখে)
    has_raqm = bool(features.check("raqm"))
    if title_lines and top_bar_height >= 30 and os.path.isfile(font_path) and has_raqm:
        draw = ImageDraw.Draw(canvas)
        layout_engine = ImageFont.Layout.RAQM
        max_text_width = canvas_size - int(round(80 * ratio))
        max_text_height = max(30, top_bar_height - int(round(24 * ratio)))

        chosen_font = None
        chosen_lines: list[str] = title_lines

        start_fs = max(36, int(round(72 * ratio)))
        min_fs = max(16, int(round(22 * ratio)))
        for font_size in range(start_fs, min_fs, -2):
            try:
                font = ImageFont.truetype(font_path, font_size, layout_engine=layout_engine)
            except Exception:
                font = ImageFont.truetype(font_path, font_size)

            wrapped_lines: list[str] = []
            for line in title_lines:
                wrapped_lines.extend(_wrap_text_to_width(draw, line, font, max_text_width))

            line_spacing = max(4, int(font_size * 0.22))
            total_h = 0
            max_w = 0
            for idx, line in enumerate(wrapped_lines):
                bbox = draw.textbbox((0, 0), line, font=font)
                w = bbox[2] - bbox[0]
                h = bbox[3] - bbox[1]
                max_w = max(max_w, w)
                total_h += h + (line_spacing if idx < len(wrapped_lines) - 1 else 0)

            if max_w <= max_text_width and total_h <= max_text_height:
                chosen_font = font
                chosen_lines = wrapped_lines
                break

        if chosen_font is None:
            chosen_font = ImageFont.truetype(font_path, min_fs, layout_engine=layout_engine)
            chosen_lines = ["\n".join(l for l in title_lines if l.strip())]

        line_spacing = max(6, int(chosen_font.size * 0.22))
        line_metrics = []
        total_block_h = 0
        for idx, line in enumerate(chosen_lines):
            bbox = draw.textbbox((0, 0), line, font=chosen_font)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
            line_metrics.append((line, w, h, bbox[0], bbox[1]))
            total_block_h += h + (line_spacing if idx < len(chosen_lines) - 1 else 0)

        current_y = max(8, (top_bar_height - total_block_h) // 2)

        for line, w, h, bx0, by0 in line_metrics:
            x = (canvas_size - w) // 2 - bx0
            y = current_y - by0
            draw.text(
                (x, y),
                line,
                font=chosen_font,
                fill=(255, 255, 255, 255),
                stroke_width=2,
                stroke_fill=(0, 0, 0, 220),
            )
            current_y += h + line_spacing

        has_anything = True

    if not has_anything:
        return False

    canvas.save(output_png, "PNG")
    return True


def _build_atempo_filter(speed: float) -> str:
    """
    FFmpeg এর atempo ফিল্টার ০.৫ থেকে ২.০ পর্যন্ত মান গ্রহণ করে।
    অডিও ও ভিডিও সিঙ্ক রাখতে চেইন ফিল্টার তৈরি করে।
    """
    if abs(speed - 1.0) < 0.001:
        return ""
    factors = []
    remaining = speed
    while remaining > 2.0:
        factors.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        factors.append("atempo=0.5")
        remaining /= 0.5
    factors.append(f"atempo={remaining:.4f}")
    return ",".join(factors)


def _build_main_audio_filter(
    speed: float,
    vocal_focus: bool,
    voice_mode: str = config.DEFAULT_VOICE_MODE,
) -> str:
    """
    মূল ভিডিওর অডিও চেইন তৈরি করে যাতে মূল ভয়েস চেনা না যায় এবং কপিরাইট-সেফ হয়:
    ১. সাইড চ্যানেলের মূল মিউজিক কমিয়ে ভোকাল আলাদা করে (stereotools)
    ২. ফরম্যান্ট-শিফটিং EQ দিয়ে গলার টোন পরিবর্তন করে
    ৩. নির্বাচিত voice_mode অনুযায়ী (+10.5% অপরিচিত / -10% গভীর / +13.5% উঁচু / +5.5% হালকা) পিচ বদলে সিঙ্ক রাখে
    ৪. মৃদু রুম ব্লেন্ড (aecho) ও dynaudnorm দিয়ে প্রাকৃতিক ও সমান ভলিউম রাখে
    """
    mode = voice_mode if voice_mode in config.VOICE_PITCH_MAP else config.DEFAULT_VOICE_MODE
    pitch = float(config.VOICE_PITCH_MAP.get(mode, 1.0)) if (vocal_focus or mode != "off") else 1.0
    fmt = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"

    if mode == "mcn":
        # ইউজারের দেওয়া MCN অ্যান্টি-কপিরাইট অডিও চেইন (সুরক্ষিত গেইন-স্টেজিংসহ যাতে ক্লিপিং না হয়):
        # সাব-বাস কাটা + ২ms ফেজ স্মিয়ার + মাল্টি-ব্যান্ড বাস/ফায়ার-ইকিউ + কম্প্যান্ড + স্টেরিও প্যান + ৩০০-৭৮০Hz ব্যান্ডপাস + পিচ ডিসগাইজ
        comp_atempo = _build_atempo_filter(speed / pitch)
        chain = [
            "aresample=48000",
            fmt,
            f"asetrate=48000*{pitch:.4f}",
            "aresample=48000",
        ]
        if comp_atempo:
            chain.append(comp_atempo)
        chain.extend([
            "bass=frequency=200:gain=-90",
            "aecho=0.9:0.6:2:0.4",
            "bass=g=3:f=110:w=20",
            "bass=g=10:f=500:w=20",
            "bass=g=3:f=300:w=30",
            "bass=g=10:f=110:w=20",
            "bass=g=15:f=110:w=40",
            "firequalizer=gain_entry='entry(0,-23);entry(250,-11.5);entry(6000,0);entry(12000,8);entry(16000,16)'",
            "compand=attacks=0.07:decays=0.5:points=-90/-90|-70/-60|-15/-15|0/-10:soft-knee=1:volume=-20:gain=3",
            "pan=stereo|c0=0.88*c0+0.12*c1|c1=0.35*c0+0.95*c1",
            "highpass=f=300",
            "lowpass=f=780",
            "dynaudnorm=f=150:g=11:p=0.75:m=8",
            "volume=0.82",
            fmt,
        ])
        return ",".join(chain)

    if vocal_focus or abs(pitch - 1.0) >= 0.001:
        comp_atempo = _build_atempo_filter(speed / pitch)
        chain = ["aresample=48000", fmt]
        if vocal_focus:
            chain.extend([
                # সাইড চ্যানেলের মূল কপিরাইট BGM ৮৬% কমিয়ে ভোকাল সামনে আনা
                "stereotools=mlev=1.18:slev=0.14",
                "highpass=f=125:p=2",
                "lowpass=f=7600:p=2",
                "equalizer=f=320:t=q:w=1.1:g=-3.0",
                "equalizer=f=950:t=q:w=1.2:g=-2.5",
                "equalizer=f=2700:t=q:w=1.2:g=3.5",
            ])
        if abs(pitch - 1.0) >= 0.001:
            chain.extend([
                f"asetrate=48000*{pitch:.4f}",
                "aresample=48000",
            ])
        if comp_atempo:
            chain.append(comp_atempo)
        # অডিও ফিঙ্গারপ্রিন্ট ভাঙতে সূক্ষ্ম স্টেরিও ফেজ ও অ্যাসিমেট্রিক প্যান (কানে স্পষ্ট শোনাবে কিন্তু অ্যালগরিদম চিনবে না)
        if vocal_focus or abs(pitch - 1.0) >= 0.04:
            chain.extend([
                "aecho=0.88:0.78:3|6.5:0.24|0.15",
                "pan=stereo|c0=0.86*c0+0.14*c1|c1=0.22*c0+0.86*c1",
            ])
        chain.extend([
            "dynaudnorm=f=140:g=11:p=0.75:m=6",
            "volume=0.88",
            fmt,
        ])
        return ",".join(chain)

    atempo = _build_atempo_filter(speed)
    chain = []
    if atempo:
        chain.append(atempo)
    chain.extend([
        "aresample=48000",
        fmt,
        "volume=0.92",
    ])
    return ",".join(chain)


def build_zoom_video_filters(
    src_w: int,
    src_h: int,
    target_w: int,
    target_h: int,
    out_fps: float,
    zoom_mode: str = config.DEFAULT_ZOOM_MODE,
) -> list[str]:
    """
    মূল ভিডিওটিকে পরিষ্কার ও প্রাণবন্ত রেখে মসৃণ জুম-ইন / জুম-আউট (Zoom In / Zoom Out) তৈরি করে:
    - ফুল-উইডথ বা ইনসেট অনুযায়ী ফ্রেম স্কেল করে এবং অ্যানিমেশন অনুযায়ী স্মুথ জুম চালায়
    - সূক্ষ্ম কন্ট্রাস্ট, উজ্জ্বলতা, স্যাচুরেশন ও আনশার্প ফিল্টার দিয়ে ভিডিও আরও ভালো ও কপিরাইট-সেফ করে
    """
    mode = zoom_mode if zoom_mode in config.ZOOM_SETTINGS_MAP else config.DEFAULT_ZOOM_MODE
    inset_ratio, amp, period, contrast, sat = config.ZOOM_SETTINGS_MAP[mode]

    if amp <= 0.0 or period <= 0.0:
        inner_w = min(target_w, max(2, int(round(target_w * inset_ratio)) // 2 * 2))
        inner_h = min(target_h, max(2, int(round(target_h * inset_ratio)) // 2 * 2))
        out_f: list[str] = []
        if inner_w < target_w or inner_h < target_h:
            out_f.extend([
                f"scale={inner_w}:{inner_h}:flags=fast_bilinear",
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black",
            ])
        else:
            out_f.append(f"scale={target_w}:{target_h}:flags=fast_bilinear")
        out_f.extend([
            f"eq=contrast={contrast:.2f}:brightness=0.015:saturation={sat:.2f}",
            "unsharp=3:3:0.35:3:3:0.0",
        ])
        return out_f

    fps_val = max(12.0, float(out_fps))
    fps_str = f"{fps_val:.3f}".rstrip("0").rstrip(".")

    pre_scale = 1.0 + amp
    pre_w = max(target_w, int(round(target_w * pre_scale)) // 2 * 2)
    pre_h = max(target_h, int(round(target_h * pre_scale)) // 2 * 2)

    inner_w = min(pre_w, max(2, int(round(pre_w * inset_ratio)) // 2 * 2))
    inner_h = min(pre_h, max(2, int(round(pre_h * inset_ratio)) // 2 * 2))

    t1 = fps_val * period
    zp = (
        f"zoompan=z='1.0+{amp:.3f}*(0.5-0.5*cos(2*PI*in/{t1:.2f}))':"
        f"d=1:"
        f"x='iw/2-(iw/zoom/2)':"
        f"y='ih/2-(ih/zoom/2)':"
        f"s={target_w}x{target_h}:fps={fps_str}"
    )
    filters_out = [f"scale={inner_w}:{inner_h}:flags=fast_bilinear"]
    if inner_w < pre_w or inner_h < pre_h:
        filters_out.append(f"pad={pre_w}:{pre_h}:(ow-iw)/2:(oh-ih)/2:color=black")
    filters_out.extend([
        zp,
        f"eq=contrast={contrast:.2f}:brightness=0.015:saturation={sat:.2f}",
        "unsharp=3:3:0.35:3:3:0.0",
    ])
    return filters_out


def build_mixed_audio_filters(
    filters: list[str],
    has_main_audio: bool,
    speed: float,
    vocal_focus: bool,
    voice_mode: str,
    bgm_idx: Optional[int],
    bgm_use_aloop: bool,
    bgm_loop_samples: int,
    bgm_volume: float,
    expected_out_dur: float,
    needs_audio_for_concat: bool = False,
    main_audio_label: str = "0:a",
) -> list[str]:
    """
    মূল ভিডিওর অডিও এবং ইউজারের দেওয়া অডিও দুইটাই এমনভাবে ব্লেন্ড ও মিক্স করে যাতে
    দুইটা মিলে একটা নতুন সুন্দর সাউন্ড তৈরি হয় এবং মূল ভয়েস বা অডিও কপিরাইট অ্যালগরিদম চিনতে না পারে:
    - ইউজারের অডিওতে (+৩.৫%) পিচ ব্লেন্ড ও কথার ফ্রিকোয়েন্সিতে (১৮০০ Hz) সামান্য জায়গা রাখা
    - কথার সময় নরম সাইডচেইন ডাকিং যাতে ব্যাকগ্রাউন্ড ফাঁকা না হয়ে সারাক্ষণ মিক্সিং থাকে
    - শেষে মাস্টার গ্লু কম্প্রেসর (acompressor) + alimiter দিয়ে ক্লিপিং-মুক্ত স্টুডিও মিক্স
    """
    fmt = "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
    clamped_bgm_vol = max(0.05, min(1.0, float(bgm_volume)))
    if bgm_idx is not None:
        if bgm_use_aloop:
            bgm_loop_chain = (
                f"[{bgm_idx}:a]aresample=48000,{fmt},"
                f"aloop=loop=-1:size={bgm_loop_samples},asetpts=N/SR/TB,"
                f"asetrate=48000*1.0350,aresample=48000,atempo=0.9662,"
                f"equalizer=f=1800:t=q:w=1.0:g=-1.5,"
                f"volume={clamped_bgm_vol:.3f},{fmt}"
            )
        else:
            bgm_loop_chain = (
                f"[{bgm_idx}:a]aresample=48000,{fmt},"
                f"asetpts=N/SR/TB,asetrate=48000*1.0350,aresample=48000,atempo=0.9662,"
                f"equalizer=f=1800:t=q:w=1.0:g=-1.5,"
                f"volume={clamped_bgm_vol:.3f},{fmt}"
            )
    else:
        bgm_loop_chain = ""

    if has_main_audio and bgm_idx is not None:
        main_filter = _build_main_audio_filter(speed, vocal_focus, voice_mode)
        filters.append(f"[{main_audio_label}]{main_filter},asplit=2[main_mix][main_sc]")
        filters.append(f"{bgm_loop_chain}[bgm_raw]")
        sc_thresh = "0.15" if voice_mode == "mcn" else "0.14"
        sc_ratio = "1.35" if voice_mode == "mcn" else "1.35"
        filters.append(
            f"[bgm_raw][main_sc]sidechaincompress=threshold={sc_thresh}:ratio={sc_ratio}:attack=25:release=200:makeup=1.22[bgm_a]"
        )
        filters.append(
            "[main_mix][bgm_a]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "acompressor=threshold=-14dB:ratio=2.4:attack=10:release=110:makeup=1.6,"
            "alimiter=limit=0.95:attack=5:release=50[aout]"
        )
        return ["-map", "[aout]", "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2"]

    if has_main_audio:
        if vocal_focus or voice_mode != "off" or abs(speed - 1.0) >= 0.001 or needs_audio_for_concat or main_audio_label != "0:a":
            main_filter = _build_main_audio_filter(speed, vocal_focus, voice_mode)
            filters.append(
                f"[{main_audio_label}]{main_filter},acompressor=threshold=-14dB:ratio=2.0:attack=10:release=120:makeup=1.4,"
                "alimiter=limit=0.95:attack=5:release=50[aout]"
            )
            return ["-map", "[aout]", "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2"]
        return ["-map", "0:a?", "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2"]

    if bgm_idx is not None:
        filters.append(
            f"{bgm_loop_chain},atrim=0:{expected_out_dur:.3f},asetpts=PTS-STARTPTS,"
            "alimiter=limit=0.95:attack=5:release=50[aout]"
        )
        return ["-map", "[aout]", "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2"]

    if needs_audio_for_concat:
        filters.append(
            f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=0:{expected_out_dur:.3f}[aout]"
        )
        return ["-map", "[aout]", "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2"]

    return []


async def run_ffmpeg_with_progress(
    cmd: list[str],
    expected_out_dur: float,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> None:
    """যেকোনো FFmpeg কমান্ড লাইভ প্রোগ্রেস (-progress pipe:1) ও ক্যানসেল সাপোর্টসহ রান করে"""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stderr_tail: list[str] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            decoded = line.decode("utf-8", errors="ignore").strip()
            if decoded:
                stderr_tail.append(decoded)
                if len(stderr_tail) > 35:
                    stderr_tail.pop(0)

    stderr_task = asyncio.create_task(_drain_stderr())

    out_time_sec = 0.0
    fps_str = "0"
    speed_str = "0.0x"
    last_cb_time = 0.0
    start_wall_time = time.monotonic()
    safe_expected = max(0.5, float(expected_out_dur))

    try:
        assert proc.stdout is not None
        while True:
            if cancel_event and cancel_event.is_set():
                proc.kill()
                raise asyncio.CancelledError("ব্যবহারকারী প্রসেসিং বাতিল করেছেন।")

            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break

            line = line_bytes.decode("utf-8", errors="ignore").strip()
            if "=" not in line:
                continue

            key, val = line.split("=", 1)
            if key == "out_time_us":
                try:
                    out_time_sec = max(0.0, int(val) / 1_000_000.0)
                except ValueError:
                    pass
            elif key == "out_time_ms" and out_time_sec == 0.0:
                try:
                    out_time_sec = max(0.0, int(val) / 1_000_000.0)
                except ValueError:
                    pass
            elif key == "fps":
                fps_str = val.strip()
            elif key == "speed":
                speed_str = val.strip()
            elif key == "progress":
                now = time.monotonic()
                is_end = val.strip() == "end"
                if is_end or (now - last_cb_time >= config.PROGRESS_UPDATE_INTERVAL):
                    last_cb_time = now
                    percent = min(100.0, (out_time_sec / safe_expected) * 100.0)
                    if is_end:
                        percent = 100.0
                        out_time_sec = safe_expected

                    eta_sec = -1.0
                    speed_match = re.search(r"([\d.]+)", speed_str)
                    if speed_match:
                        sp_val = float(speed_match.group(1))
                        if sp_val > 0.01:
                            eta_sec = max(0.0, (safe_expected - out_time_sec) / sp_val)
                    elif out_time_sec > 1.0:
                        elapsed = now - start_wall_time
                        rate = out_time_sec / max(elapsed, 0.1)
                        eta_sec = max(0.0, (safe_expected - out_time_sec) / max(rate, 0.01))

                    if progress_callback:
                        await progress_callback(
                            out_time_sec,
                            safe_expected,
                            percent,
                            fps_str,
                            speed_str,
                            eta_sec,
                        )

        await proc.wait()
        await stderr_task

        if proc.returncode != 0:
            err_msg = "\n".join(stderr_tail[-12:])
            raise RuntimeError(f"FFmpeg এরর (কোড {proc.returncode}):\n{err_msg}")
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        raise


async def generate_thumbnail(video_path: str, thumb_path: str) -> Optional[str]:
    """টেলিগ্রামে আপলোডের সময় প্রিভিউ থাম্বনেইল হিসেবে ব্যবহারের জন্য ১টি ফ্রেম বের করে"""
    cmd = [
        "ffmpeg",
        "-y",
        "-ss", "2",
        "-i", video_path,
        "-vframes", "1",
        "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
        "-q:v", "3",
        thumb_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    if proc.returncode == 0 and os.path.isfile(thumb_path):
        return thumb_path
    return None


async def process_video_part(
    input_path: str,
    output_path: str,
    video_info: VideoInfo,
    title_lines: list[str],
    speed: float = 1.05,
    canvas_size: int = config.CANVAS_SIZE,
    left_overlay_path: Optional[str] = None,
    right_overlay_path: Optional[str] = None,
    bgm_path: Optional[str] = None,
    bgm_volume: float = config.DEFAULT_BGM_VOLUME,
    mirror: bool = False,
    vocal_focus: bool = True,
    voice_mode: str = config.DEFAULT_VOICE_MODE,
    zoom_mode: str = config.DEFAULT_ZOOM_MODE,
    start_sec: Optional[float] = None,
    segment_duration: Optional[float] = None,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> None:
    """
    মূল ভিডিওর একটি অংশ (বা পুরো ভিডিও) দ্রুত এডিট করে:
    ১. ১:১ স্কয়ার ফ্রেম (540p/720p/1080p) ও কালো ব্যাকগ্রাউন্ড
    ২. নিচের বাম ও ডান PNG ওভারলে + উপরের বাংলা টেক্সট (একটি প্রি-কম্পোজিট PNG-তে)
    ৩. স্পিড অ্যাডজাস্টমেন্ট (অডিও + ভিডিও সিঙ্ক)
    ৪. ঐচ্ছিক কপিরাইট-ফ্রি ব্যাকগ্রাউন্ড মিউজিক লুপ করে মূল ভয়েসের সাথে মিক্সিং ও মূল মিউজিক কমানো
    ৫. লাইভ FFmpeg প্রোগ্রেস (-progress pipe:1)
    """
    canvas = canvas_size or config.CANVAS_SIZE
    scaled_w, scaled_h, top_bar_h = compute_fb_video_geometry(
        video_info.width, video_info.height, canvas
    )

    left_ov = left_overlay_path or config.LEFT_OVERLAY_PATH
    right_ov = right_overlay_path or config.RIGHT_OVERLAY_PATH

    # সব ওভারলে ও বাংলা টেক্সট একবারে একটি স্বচ্ছ স্কয়ার PNG-তে বসিয়ে নেওয়া
    overlay_png_path = f"{output_path}.overlay.png"
    has_overlay_png = render_composite_overlay_png(
        title_lines=title_lines,
        output_png=overlay_png_path,
        top_bar_height=max(top_bar_h, int(round(120 * (canvas / 1080.0)))),
        left_overlay_path=left_ov,
        right_overlay_path=right_ov,
        canvas_size=canvas,
        font_path=config.FONT_PATH,
    )

    # কমান্ড তৈরি শুরু
    cmd = ["ffmpeg", "-y", "-threads", "0", "-filter_threads", "0", "-filter_complex_threads", "0"]

    # বড় ভিডিও দ্রুত কাটার জন্য -ss ইনপুটের আগে বসানো হয়েছে
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])

    if segment_duration is not None and segment_duration > 0:
        cmd.extend(["-t", f"{segment_duration:.3f}"])

    cmd.extend(["-i", input_path])

    next_input_idx = 1
    overlay_idx: Optional[int] = None
    if has_overlay_png and os.path.isfile(overlay_png_path):
        overlay_idx = next_input_idx
        cmd.extend(["-i", overlay_png_path])
        next_input_idx += 1

    bgm_idx: Optional[int] = None
    bgm_use_aloop = False
    bgm_loop_samples = 28800000
    if bgm_path and os.path.isfile(bgm_path):
        bgm_idx = next_input_idx
        try:
            bgm_dur = await probe_audio(bgm_path)
        except Exception:
            bgm_dur = 0.0
        if 0.1 < bgm_dur <= 360.0:
            bgm_use_aloop = True
            bgm_loop_samples = max(48000, int(math.ceil((bgm_dur + 2.0) * 48000)))
            cmd.extend(["-i", bgm_path])
        else:
            cmd.extend(["-stream_loop", "-1", "-i", bgm_path])
        next_input_idx += 1

    # Filter Complex তৈরি করা:
    # ১) প্রান্তের লোগো/ওয়াটারমার্ক বাদ দিয়ে ও আকার মিলিয়ে সেন্টার-ক্রপ (~৬% প্রান্ত বাদ + বড় ফ্রেম)
    # ২) ফুল-উইডথ Zoom In/Out + কালার ও শার্পনেস বুস্ট + মিরর + স্কয়ার প্যাড
    filters = []

    v_chain = []
    if abs(speed - 1.0) >= 0.001:
        v_chain.append(f"setpts=PTS/{speed:.4f}")

    # স্ট্রেচ ছাড়াই scaled_w:scaled_h অনুপাতে প্রান্তের অংশ ক্রপ করে বড় করে নেওয়া
    target_ar = scaled_w / max(1, scaled_h)
    v_chain.append(
        f"crop='floor(min(iw*0.94\\,ih*0.94*{target_ar:.5f})/2)*2':"
        f"'floor(min(ih*0.94\\,iw*0.94/{target_ar:.5f})/2)*2'"
    )

    if canvas <= 540 and video_info.fps > 25.0:
        target_fps = 24
    elif video_info.fps > config.MAX_OUTPUT_FPS + 0.5:
        target_fps = config.MAX_OUTPUT_FPS
    else:
        target_fps = max(15, min(config.MAX_OUTPUT_FPS, int(round(video_info.fps or 24.0))))

    zoom_active = zoom_mode in config.ZOOM_SETTINGS_MAP and config.ZOOM_SETTINGS_MAP[zoom_mode][1] > 0.0
    if zoom_active or (canvas <= 540 and video_info.fps > 25.0) or (video_info.fps > config.MAX_OUTPUT_FPS + 0.5):
        v_chain.append(f"fps={target_fps}")

    v_chain.extend(
        build_zoom_video_filters(
            src_w=scaled_w,
            src_h=scaled_h,
            target_w=scaled_w,
            target_h=scaled_h,
            out_fps=target_fps,
            zoom_mode=zoom_mode,
        )
    )
    if mirror:
        v_chain.append("hflip")
    v_chain.append(f"pad={canvas}:{canvas}:(ow-iw)/2:(oh-ih)/2:color=black")
    v_chain.append("setsar=1")
    v_chain.append("format=yuv420p")
    filters.append(f"[0:v]{','.join(v_chain)}[vbase]")

    current_v = "vbase"

    if overlay_idx is not None:
        filters.append(f"[{current_v}][{overlay_idx}:v]overlay=x=0:y=0:eval=init:format=yuv420[vout]")
        current_v = "vout"

    # যদি Pillow libraqm না থাকে তবে ফলব্যাক হিসেবে FFmpeg drawtext
    if not features.check("raqm") and title_lines and os.path.isfile(config.FONT_PATH):
        txt_file = f"{output_path}.txt"
        with open(txt_file, "w", encoding="utf-8") as tf:
            tf.write("\n".join(title_lines))
        safe_font = config.FONT_PATH.replace("\\", "/").replace(":", "\\:")
        safe_txt = txt_file.replace("\\", "/").replace(":", "\\:")
        y_pos = max(10, (top_bar_h - 45) // 2)
        filters.append(
            f"[{current_v}]drawtext=fontfile='{safe_font}':textfile='{safe_txt}':"
            f"fontcolor=white:fontsize={int(36 * (canvas / 1080.0))}:x=(w-text_w)/2:y={y_pos}[vtxt]"
        )
        current_v = "vtxt"

    # প্রসেসড আউটপুটের আনুমানিক মোট দৈর্ঘ্য (স্পিড হিসাব করে)
    source_seg_dur = segment_duration if segment_duration else video_info.duration
    if start_sec is not None and segment_duration is None:
        source_seg_dur = max(1.0, video_info.duration - start_sec)
    expected_out_dur = max(1.0, source_seg_dur / max(speed, 0.1))

    # অডিও স্পিড সিঙ্ক, ভয়েস চেঞ্জ এবং ব্যাকগ্রাউন্ড মিউজিক মিক্সিং
    audio_map_args = build_mixed_audio_filters(
        filters=filters,
        has_main_audio=video_info.has_audio,
        speed=speed,
        vocal_focus=vocal_focus,
        voice_mode=voice_mode,
        bgm_idx=bgm_idx,
        bgm_use_aloop=bgm_use_aloop,
        bgm_loop_samples=bgm_loop_samples,
        bgm_volume=bgm_volume,
        expected_out_dur=expected_out_dur,
        needs_audio_for_concat=False,
    )
    if audio_map_args and not video_info.has_audio and bgm_idx is not None and "-shortest" not in audio_map_args:
        audio_map_args.append("-shortest")

    if canvas <= 540:
        maxrate = config.FFMPEG_MAXRATE_540
        bufsize = config.FFMPEG_BUFSIZE_540
    elif canvas <= 720:
        maxrate = config.FFMPEG_MAXRATE_720
        bufsize = config.FFMPEG_BUFSIZE_720
    else:
        maxrate = config.FFMPEG_MAXRATE_1080
        bufsize = config.FFMPEG_BUFSIZE_1080

    cmd.extend([
        "-filter_complex", ";".join(filters),
        "-map", f"[{current_v}]",
        *audio_map_args,
        "-c:v", "libx264",
        "-preset", config.FFMPEG_PRESET,
        "-crf", config.FFMPEG_CRF,
        "-x264-params", "rc-lookahead=0:sync-lookahead=0",
        "-threads", "0",
        "-maxrate", maxrate,
        "-bufsize", bufsize,
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        output_path,
    ])

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stderr_tail: list[str] = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            decoded = line.decode("utf-8", errors="ignore").strip()
            if decoded:
                stderr_tail.append(decoded)
                if len(stderr_tail) > 35:
                    stderr_tail.pop(0)

    stderr_task = asyncio.create_task(_drain_stderr())

    # লাইভ প্রোগ্রেস পার্সিং ভেরিয়েবল
    out_time_sec = 0.0
    fps_str = "0"
    speed_str = "0.0x"
    last_cb_time = 0.0
    start_wall_time = time.monotonic()

    try:
        assert proc.stdout is not None
        while True:
            if cancel_event and cancel_event.is_set():
                proc.kill()
                raise asyncio.CancelledError("ব্যবহারকারী প্রসেসিং বাতিল করেছেন।")

            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break

            line = line_bytes.decode("utf-8", errors="ignore").strip()
            if "=" not in line:
                continue

            key, val = line.split("=", 1)
            if key == "out_time_us":
                try:
                    out_time_sec = max(0.0, int(val) / 1_000_000.0)
                except ValueError:
                    pass
            elif key == "out_time_ms" and out_time_sec == 0.0:
                try:
                    out_time_sec = max(0.0, int(val) / 1_000_000.0)
                except ValueError:
                    pass
            elif key == "fps":
                fps_str = val.strip()
            elif key == "speed":
                speed_str = val.strip()
            elif key == "progress":
                now = time.monotonic()
                is_end = val.strip() == "end"
                if is_end or (now - last_cb_time >= config.PROGRESS_UPDATE_INTERVAL):
                    last_cb_time = now
                    percent = min(100.0, (out_time_sec / expected_out_dur) * 100.0)
                    if is_end:
                        percent = 100.0
                        out_time_sec = expected_out_dur

                    # FFmpeg স্পিড অথবা ওয়াল-ক্লক টাইম থেকে ETA হিসাব করা
                    eta_sec = -1.0
                    speed_match = re.search(r"([\d.]+)", speed_str)
                    if speed_match:
                        sp_val = float(speed_match.group(1))
                        if sp_val > 0.01:
                            eta_sec = max(0.0, (expected_out_dur - out_time_sec) / sp_val)
                    elif out_time_sec > 1.0:
                        elapsed = now - start_wall_time
                        rate = out_time_sec / max(elapsed, 0.1)
                        eta_sec = max(0.0, (expected_out_dur - out_time_sec) / max(rate, 0.01))

                    if progress_callback:
                        await progress_callback(
                            out_time_sec,
                            expected_out_dur,
                            percent,
                            fps_str,
                            speed_str,
                            eta_sec,
                        )

        await proc.wait()
        await stderr_task

        if proc.returncode != 0:
            err_msg = "\n".join(stderr_tail[-12:])
            raise RuntimeError(f"FFmpeg এরর (কোড {proc.returncode}):\n{err_msg}")

    finally:
        # সাময়িক কম্পোজিট ওভারলে PNG এবং টেক্সট ফাইল মুছে ফেলা
        for temp_f in (overlay_png_path, f"{output_path}.txt"):
            if os.path.isfile(temp_f):
                try:
                    os.remove(temp_f)
                except OSError:
                    pass
