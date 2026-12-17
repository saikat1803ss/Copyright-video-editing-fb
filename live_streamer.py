import asyncio
import json
import os
import re
import subprocess
import time
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont

import config


USER_DATA_DIR = os.path.join(config.ASSETS_DIR, "users")
_CONTROL_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def _user_dir(user_id: int) -> str:
    path = os.path.join(USER_DATA_DIR, str(int(user_id)))
    os.makedirs(path, exist_ok=True)
    return path


def _keys_path(user_id: int) -> str:
    return os.path.join(_user_dir(user_id), "live_keys.json")


def get_live_logo_path(user_id: int) -> str:
    return os.path.join(_user_dir(user_id), "live_logo.png")


def validate_stream_key(raw_key: str) -> str:
    key = (raw_key or "").strip()
    if not key:
        raise ValueError("Stream Key খালি রাখা যাবে না।")
    # If the user pasted a full FB/YT RTMP(S) URL, extract the stream key part
    for prefix in (
        "rtmps://live-api-s.facebook.com:443/rtmp/",
        "rtmp://live-api-s.facebook.com:80/rtmp/",
        "rtmps://a.rtmps.youtube.com:443/live2/",
        "rtmps://a.rtmps.youtube.com/live2/",
        "rtmp://a.rtmp.youtube.com/live2/",
    ):
        if key.lower().startswith(prefix.lower()):
            key = key[len(prefix):].strip()
            break
    if not key:
        raise ValueError("Stream Key খালি রাখা যাবে না।")
    if len(key) < 6 or len(key) > 512:
        raise ValueError("Stream Key এর দৈর্ঘ্য সঠিক নয়।")
    if _CONTROL_CHARS_RE.search(key):
        raise ValueError("Stream Key এর ভেতরে স্পেস বা নতুন লাইন থাকা যাবে না।")
    return key


def mask_stream_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return "সেভ করা নেই"
    if len(k) <= 4:
        return "••••"
    return f"••••{k[-4:]}"


def load_live_keys(user_id: int) -> dict[str, str]:
    path = _keys_path(user_id)
    if not os.path.isfile(path):
        return {"fb": "", "yt": ""}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"fb": "", "yt": ""}
        return {
            "fb": str(data.get("fb", "")).strip(),
            "yt": str(data.get("yt", "")).strip(),
        }
    except Exception:
        return {"fb": "", "yt": ""}


def save_live_key(user_id: int, platform: str, raw_key: str) -> str:
    if platform not in ("fb", "yt"):
        raise ValueError("অবৈধ প্ল্যাটফর্ম।")
    cleaned = validate_stream_key(raw_key)
    keys = load_live_keys(user_id)
    keys[platform] = cleaned
    path = _keys_path(user_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(keys, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return cleaned


def delete_live_key(user_id: int, platform: str) -> None:
    if platform not in ("fb", "yt"):
        return
    keys = load_live_keys(user_id)
    keys[platform] = ""
    path = _keys_path(user_id)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(keys, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def normalize_logo_image(src_path: str, dst_path: str, max_size: int = 420) -> str:
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    with Image.open(src_path) as im:
        im = im.convert("RGBA")
        im.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        im.save(dst_path, "PNG")
    return dst_path


def find_bengali_font() -> Optional[str]:
    candidates = [
        config.FONT_PATH,
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSerifBengali-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _load_font(font_size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_path = find_bengali_font()
    if font_path:
        try:
            return ImageFont.truetype(font_path, font_size, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            try:
                return ImageFont.truetype(font_path, font_size)
            except Exception:
                pass
    return ImageFont.load_default()


def render_floating_text_png(
    text: str,
    out_path: str,
    font_size: int = 38,
    text_color: tuple[int, int, int, int] = (255, 255, 255, 255),
    bg_color: tuple[int, int, int, int] = (15, 23, 42, 205),
    border_color: tuple[int, int, int, int] = (239, 68, 68, 235),
) -> tuple[int, int]:
    """Render Bengali/English overlay text to a sharp transparent RGBA PNG."""
    clean = (text or "").strip()
    if not clean:
        raise ValueError("ওভারলে লেখা খালি।")

    # Limit lines so the floating badge always fits inside the video frame
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()][:3]
    clean = "\n".join(lines) if lines else clean

    font = _load_font(font_size)
    dummy = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    draw = ImageDraw.Draw(dummy)
    bbox = draw.multiline_textbbox((0, 0), clean, font=font, spacing=8, align="center")
    tw = max(1, int(bbox[2] - bbox[0]))
    th = max(1, int(bbox[3] - bbox[1]))

    pad_x = 26
    pad_y = 16
    shadow_pad = 8
    radius = 18

    width = tw + pad_x * 2 + shadow_pad * 2
    height = th + pad_y * 2 + shadow_pad * 2

    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Soft shadow
    d.rounded_rectangle(
        (shadow_pad + 2, shadow_pad + 4, width - shadow_pad + 2, height - shadow_pad + 4),
        radius=radius,
        fill=(0, 0, 0, 95),
    )
    # Pill badge background + accent border
    d.rounded_rectangle(
        (shadow_pad, shadow_pad, width - shadow_pad, height - shadow_pad),
        radius=radius,
        fill=bg_color,
        outline=border_color,
        width=3,
    )
    # Crisp text with subtle outline shadow
    tx = shadow_pad + pad_x - bbox[0]
    ty = shadow_pad + pad_y - bbox[1]
    d.multiline_text((tx + 1, ty + 2), clean, font=font, fill=(0, 0, 0, 150), spacing=8, align="center")
    d.multiline_text((tx, ty), clean, font=font, fill=text_color, spacing=8, align="center")

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    img.save(out_path, "PNG")
    return width, height


def redact_secrets(message: str, secrets: list[str]) -> str:
    safe = message or ""
    for sec in secrets:
        s = (sec or "").strip()
        if s and len(s) >= 4:
            safe = safe.replace(s, "••••" + s[-4:])
    return safe


def build_rtmp_targets(platform: str, fb_key: str = "", yt_key: str = "") -> list[str]:
    fb = (fb_key or "").strip()
    yt = (yt_key or "").strip()
    targets: list[str] = []
    if platform in ("fb", "both"):
        if not fb:
            raise ValueError("Facebook Stream Key দেওয়া হয়নি।")
        targets.append(f"{config.LIVE_FB_RTMP_BASE}{validate_stream_key(fb)}")
    if platform in ("yt", "both"):
        if not yt:
            raise ValueError("YouTube Stream Key দেওয়া হয়নি।")
        targets.append(f"{config.LIVE_YT_RTMP_BASE}{validate_stream_key(yt)}")
    if not targets:
        raise ValueError("কোনো লাইভ প্ল্যাটফর্ম নির্বাচন করা হয়নি।")
    return targets


def _probe_has_audio(video_path: str) -> bool:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                video_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return bool((res.stdout or "").strip())
    except Exception:
        return False


def probe_video_info(video_path: str) -> dict[str, float | int]:
    info: dict[str, float | int] = {"width": 1280, "height": 720, "duration": 0.0}
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-of",
                "json",
                video_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        data = json.loads(res.stdout or "{}")
        streams = data.get("streams") or []
        if streams:
            info["width"] = int(streams[0].get("width") or 1280)
            info["height"] = int(streams[0].get("height") or 720)
        fmt = data.get("format") or {}
        if fmt.get("duration"):
            info["duration"] = float(fmt["duration"])
    except Exception:
        pass
    return info


def _quality_profile(quality: str) -> tuple[str, str, str]:
    """Return (scale_filter, video_bitrate, bufsize)."""
    if quality == "1080p":
        return (
            "scale=w=1920:h=1080:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "4200k",
            "8400k",
        )
    if quality == "original":
        return ("scale=trunc(iw/2)*2:trunc(ih/2)*2", "3000k", "6000k")
    return (
        "scale=w=1280:h=720:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "2500k",
        "5000k",
    )


def _escape_tee_target(url: str) -> str:
    return url.replace("\\", "\\\\").replace(":", "\\:").replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def build_live_ffmpeg_cmd(
    video_path: str,
    output_targets: list[str],
    quality: str = "720p",
    loop: bool = True,
    text_png_path: Optional[str] = None,
    text_motion: str = "roam",
    logo_path: Optional[str] = None,
    trim_start: float = 0.0,
    trim_end: Optional[float] = None,
    realtime: bool = True,
    max_duration: Optional[float] = None,
) -> list[str]:
    if not output_targets:
        raise ValueError("No output targets provided.")

    has_audio = _probe_has_audio(video_path)
    cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-progress", "pipe:1", "-nostats", "-y"]

    if realtime:
        cmd.append("-re")
    if loop:
        cmd.extend(["-stream_loop", "-1"])
    if trim_start and trim_start > 0:
        cmd.extend(["-ss", f"{float(trim_start):.3f}"])
    if trim_end and trim_end > 0 and (not trim_start or trim_end > trim_start):
        cmd.extend(["-to", f"{float(trim_end):.3f}"])
    cmd.extend(["-i", video_path])

    next_idx = 1
    logo_idx: Optional[int] = None
    text_idx: Optional[int] = None
    audio_idx: int = 0

    if logo_path and os.path.isfile(logo_path):
        cmd.extend(["-loop", "1", "-i", logo_path])
        logo_idx = next_idx
        next_idx += 1

    if text_png_path and os.path.isfile(text_png_path):
        cmd.extend(["-loop", "1", "-i", text_png_path])
        text_idx = next_idx
        next_idx += 1

    if not has_audio:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
        audio_idx = next_idx
        next_idx += 1

    scale_expr, v_bitrate, v_bufsize = _quality_profile(quality)
    filters: list[str] = [f"[0:v]{scale_expr},setsar=1,format=yuv420p[base]"]
    current_v = "base"

    if logo_idx is not None:
        filters.append(f"[{logo_idx}:v]scale=-1:min(120\\,ih):force_original_aspect_ratio=decrease[lg]")
        filters.append(f"[{current_v}][lg]overlay=x=W-w-24:y=24:shortest=1[vlogo]")
        current_v = "vlogo"

    if text_idx is not None:
        if text_motion == "marquee":
            overlay_expr = "x='W-mod(t*120,W+w)':y='H-h-34'"
        elif text_motion == "static":
            overlay_expr = "x='24':y='24'"
        else:
            # Smooth bouncing motion across all edges of the video frame
            overlay_expr = (
                "x='abs(mod(t*95,2*max(2,W-w))-max(2,W-w))':"
                "y='abs(mod(t*68,2*max(2,H-h))-max(2,H-h))'"
            )
        filters.append(f"[{text_idx}:v]scale=min(iw\\,640):-1:force_original_aspect_ratio=decrease[txt]")
        filters.append(f"[{current_v}][txt]overlay={overlay_expr}:shortest=1[vout]")
        current_v = "vout"

    cmd.extend(["-filter_complex", ";".join(filters)])
    cmd.extend(["-map", f"[{current_v}]", "-map", f"{audio_idx}:a:0"])

    if max_duration and max_duration > 0:
        cmd.extend(["-t", f"{float(max_duration):.2f}"])

    if not has_audio:
        cmd.append("-shortest")

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-profile:v",
            "main",
            "-level",
            "4.0",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-g",
            "60",
            "-keyint_min",
            "60",
            "-sc_threshold",
            "0",
            "-force_key_frames",
            "expr:gte(t,n_forced*2)",
            "-b:v",
            v_bitrate,
            "-maxrate",
            v_bitrate,
            "-bufsize",
            v_bufsize,
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-ac",
            "2",
        ]
    )

    if len(output_targets) == 1:
        is_rtmp = output_targets[0].startswith(("rtmp://", "rtmps://"))
        cmd.extend(["-flvflags", "no_duration_filesize"])
        if is_rtmp:
            cmd.extend(["-rtmp_live", "live"])
        cmd.extend(["-f", "flv", output_targets[0]])
    else:
        tee_parts = [
            f"[f=flv:flvflags=no_duration_filesize:onfail=ignore]{_escape_tee_target(url)}"
            for url in output_targets
        ]
        cmd.extend(["-f", "tee", "|".join(tee_parts)])

    return cmd


async def run_live_stream(
    cmd: list[str],
    cancel_event: asyncio.Event,
    secrets_to_redact: Optional[list[str]] = None,
    on_status: Optional[Callable[[dict[str, str | float]], asyncio.Future | object]] = None,
) -> dict[str, object]:
    """Run an FFmpeg live stream subprocess with graceful cancellation and live telemetry."""
    secrets = secrets_to_redact or []
    start_time = time.monotonic()
    last_report = 0.0
    stderr_lines: list[str] = []

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = redact_secrets(line.decode("utf-8", errors="ignore").strip(), secrets)
            if text:
                stderr_lines.append(text)
                if len(stderr_lines) > 25:
                    stderr_lines.pop(0)

    stderr_task = asyncio.create_task(_drain_stderr())

    stats: dict[str, str | float] = {
        "elapsed": 0.0,
        "fps": "0",
        "speed": "0x",
        "bitrate": "0kbits/s",
    }

    async def _watch_cancel() -> None:
        await cancel_event.wait()
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    cancel_task = asyncio.create_task(_watch_cancel())

    try:
        assert proc.stdout is not None
        while True:
            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8", errors="ignore").strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k == "fps":
                stats["fps"] = v.strip()
            elif k == "speed":
                stats["speed"] = v.strip()
            elif k == "bitrate":
                stats["bitrate"] = v.strip()
            elif k == "progress":
                now = time.monotonic()
                stats["elapsed"] = now - start_time
                if on_status and (now - last_report >= 2.5 or v == "end"):
                    last_report = now
                    res = on_status(dict(stats))
                    if asyncio.iscoroutine(res):
                        await res

        rc = await proc.wait()
    finally:
        cancel_task.cancel()
        try:
            await cancel_task
        except asyncio.CancelledError:
            pass
        await stderr_task

    elapsed = time.monotonic() - start_time
    stopped_by_user = cancel_event.is_set()
    err_msg = ""
    if not stopped_by_user and rc != 0:
        meaningful = [
            ln for ln in stderr_lines
            if "Failed to update header with correct" not in ln
        ]
        chosen = meaningful[-3:] if meaningful else stderr_lines[-3:]
        err_msg = redact_secrets(" | ".join(chosen), secrets) or f"FFmpeg exited with code {rc}"

    return {
        "stopped_by_user": stopped_by_user,
        "returncode": rc,
        "elapsed": elapsed,
        "error": err_msg,
    }
