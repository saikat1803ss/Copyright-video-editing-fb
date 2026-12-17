import asyncio
from datetime import datetime, timedelta, timezone
import logging
import math
import os
import re
import time
import types
import uuid
from dataclasses import dataclass, field
from typing import Optional

from PIL import Image
from pyrogram import Client, filters
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
from editor import (
    check_system_capabilities,
    format_bytes,
    format_duration,
    generate_thumbnail,
    make_progress_bar,
    normalize_bgm_audio,
    probe_video,
    process_video_part,
)
from yt_editor import (
    IbgLayout,
    detect_ibg_layout,
    load_ibg_layout,
    process_youtube_copyright_video,
    save_ibg_layout,
)
from tiktok_editor import process_tiktok_video
from highlight_cutter import (
    analyze_highlight_segments,
    process_highlight_video,
    rearrange_trim_and_move_end,
    split_video_cut_part,
)
from live_streamer import (
    build_live_ffmpeg_cmd,
    build_rtmp_targets,
    delete_live_key,
    get_live_logo_path,
    load_live_keys,
    mask_stream_key,
    normalize_logo_image,
    redact_secrets,
    render_floating_text_png,
    run_live_stream,
    save_live_key,
)
from fast_transfer import configure_fast_sessions, fast_download_video, fast_save_file

# বড় ফাইল ট্রান্সফারে টাইমআউট এড়াতে Pyrogram সেশন অপটিমাইজ করা
configure_fast_sessions()

# লগিং কনফিগারেশন (টার্মিনালে বটের কানেকশন ও এরর পরিষ্কার দেখার জন্য)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("video_bot")

# ৩-ধাপের স্বাধীন সমান্তরাল কনকারেন্সি: ডাউনলোডিং + এডিটিং + আপলোডিং একসাথে সুপারফাস্ট গতিতে চলবে
download_semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_DOWNLOADS)
edit_semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_EDITS)
upload_semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_UPLOADS)
studio_stage_counts: dict[str, int] = {"dl": 0, "edit": 0, "up": 0}

# চলমান জবসমূহ ট্র্যাক করা: job_id -> {"user_id": int, "file_name": str, "cancel_event": asyncio.Event}
active_jobs: dict[str, dict] = {}


@dataclass
class JobDraft:
    """ব্যবহারকারী ভিডিও পাঠানোর পর তার পছন্দের টুল ও সেটিংস সংরক্ষণের ক্লাস"""
    user_id: int
    chat_id: int
    video_msg_id: int
    menu_msg_id: int
    file_name: str
    file_size: int
    tg_duration: float
    tool_mode: str = "fb"  # "fb" | "yt" | "tk" | "hl" | "cut" | "live"
    # Facebook Tool সেটিংস
    speed: float = config.DEFAULT_SPEED
    canvas_size: int = config.CANVAS_SIZE
    split_minutes: Optional[int] = None  # None মানে পুরো ভিডিও একসাথে
    title_text: str = config.DEFAULT_TITLE
    mix_bgm: bool = False
    bgm_volume: float = config.DEFAULT_BGM_VOLUME
    vocal_focus: bool = True
    voice_mode: str = config.DEFAULT_VOICE_MODE
    zoom_mode: str = config.DEFAULT_ZOOM_MODE
    mirror_video: bool = False
    # YouTube Copyright Tool সেটিংস
    yt_height: int = config.YT_DEFAULT_HEIGHT
    yt_side: str = "left"  # "left" অথবা "right"
    yt_speed: float = config.YT_DEFAULT_SPEED
    yt_mix_bgm: bool = False
    yt_bgm_volume: float = config.YT_DEFAULT_BGM_VOLUME
    yt_vocal_focus: bool = True
    yt_voice_mode: str = config.YT_DEFAULT_VOICE_MODE
    yt_zoom_mode: str = config.DEFAULT_ZOOM_MODE
    yt_mcn_crop: bool = config.YT_DEFAULT_MCN_CROP
    yt_mirror: bool = False
    yt_cb_mode: str = "middle"  # "middle" | "before_2m" | "end" | "intro" | "frame2" | "overlay"
    yt_myvid_mode: str = "end"  # "end" | "middle" | "before_2m" | "intro" | "frame2"
    # TikTok 9:16 এডিটিং টুল সেটিংস
    tk_width: int = config.TK_DEFAULT_WIDTH
    tk_split_minutes: Optional[int] = config.TK_DEFAULT_SPLIT_MINUTES
    tk_use_overlay: bool = True
    tk_use_text: bool = True
    tk_show_date: bool = True
    tk_title_text: str = config.DEFAULT_TITLE
    tk_speed: float = config.DEFAULT_SPEED
    tk_mix_bgm: bool = False
    tk_bgm_volume: float = config.DEFAULT_BGM_VOLUME
    tk_vocal_focus: bool = True
    tk_voice_mode: str = config.DEFAULT_VOICE_MODE
    tk_zoom_mode: str = config.DEFAULT_ZOOM_MODE
    tk_mirror: bool = False
    # Facebook ভিডিও হাইলাইট টুল সেটিংস
    hl_minutes: int = config.HL_DEFAULT_MINUTES
    hl_style: str = "fb"  # "fb" = 1:1 Facebook মোড, "raw" = আসল ফ্রেম
    hl_canvas_size: int = config.CANVAS_SIZE
    hl_use_overlays: bool = True
    hl_use_text: bool = True
    hl_title_text: str = config.DEFAULT_TITLE
    hl_speed: float = config.DEFAULT_SPEED
    hl_mix_bgm: bool = False
    hl_bgm_volume: float = config.DEFAULT_BGM_VOLUME
    hl_vocal_focus: bool = True
    hl_voice_mode: str = config.DEFAULT_VOICE_MODE
    hl_zoom_mode: str = config.DEFAULT_ZOOM_MODE
    hl_mirror: bool = False
    # ডেডিকেটেড ভিডিও কাটিং ও ট্রিম টুল সেটিংস
    cut_minutes: Optional[int] = None  # None মানে পুরো বাকি অংশ (ভাগ ছাড়া)
    cut_fast_copy: bool = True
    cut_fast_copy_manual: bool = False
    trim_start_sec: float = 0.0
    trim_end_sec: float = 0.0
    move_end_sec: float = 0.0
    # লাইভ স্ট্রিমিং সেটিংস (Facebook Live / YouTube Live / Both RTMP)
    live_platform: str = config.LIVE_DEFAULT_PLATFORM
    live_quality: str = config.LIVE_DEFAULT_QUALITY
    live_loop: bool = config.LIVE_DEFAULT_LOOP
    live_use_text: bool = False
    live_text: str = ""
    live_text_motion: str = config.LIVE_DEFAULT_TEXT_MOTION
    live_use_logo: bool = False
    awaiting_input: Optional[str] = None
    created_at: float = field(default_factory=time.time)


# একাধিক ভিডিওর ড্রাফট মেসেজ কী (chat_id, menu_msg_id) অনুযায়ী সংরক্ষণ (একসাথে ৩-৪+ ভিডিও সেটআপের জন্য)
drafts_by_msg: dict[tuple[int, int], JobDraft] = {}
user_active_draft_key: dict[int, tuple[int, int]] = {}
user_default_tool: dict[int, str] = {}

# ইউজার যখন ওভারলে PNG পাঠাবে তখন কোন পাশের ছবি আশা করা হচ্ছে ("left", "right", "both_left")
awaiting_overlay: dict[int, str] = {}

# ইউজার যখন TikTok উপরের ওভারলে ছবি পাঠাবে তা ট্র্যাক করা
awaiting_tk_overlay: dict[int, bool] = {}

# ইউজার যখন লাইভ স্ট্রিম লোগো/ওভারলে ছবি পাঠাবে তা ট্র্যাক করা
awaiting_live_logo: dict[int, bool] = {}

# ইউজার যখন ফেসবুক/টিকটক/হাইলাইট টুলের ব্যাকগ্রাউন্ড মিউজিক অডিও পাঠাবে তা ট্র্যাক করা
awaiting_bgm: dict[int, bool] = {}

# ইউজার যখন YouTube Copyright Tool এর জন্য IBG / CB / My Video / YT BGM পাঠাবে তা ট্র্যাক করা
awaiting_yt_media: dict[int, str] = {}

ALLOWED_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac", ".wma"}


def to_bn_digits(num: int) -> str:
    """ইংরেজি সংখ্যাকে বাংলা অঙ্কে রূপান্তর করে (যেমন 1 -> ১)"""
    return str(num).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


def _today_bd_date() -> str:
    """বাংলাদেশের (UTC+6) আজকের তারিখ DD-MM-YYYY ফরম্যাটে দেয়"""
    bd_tz = timezone(timedelta(hours=6))
    return datetime.now(bd_tz).strftime("%d-%m-%Y")


def _format_num_bn(val: float) -> str:
    if abs(val - round(val)) < 0.05:
        return to_bn_digits(int(round(val)))
    return f"{val:.1f}".translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))


def _format_trim_bn(seconds: float) -> str:
    """ট্রিমের সময় বাংলায় সুন্দরভাবে দেখায় (যেমন: ৫ সেকেন্ড, ১ মিনিট ১০ সেকেন্ড)"""
    sec = max(0.0, float(seconds or 0.0))
    if sec <= 0.05:
        return "০ সেকেন্ড (বন্ধ)"
    total_int = int(round(sec))
    if abs(sec - total_int) >= 0.05 and sec < 60.0:
        return f"{_format_num_bn(sec)} সেকেন্ড"
    hours = total_int // 3600
    mins = (total_int % 3600) // 60
    rem_s = total_int % 60
    parts: list[str] = []
    if hours > 0:
        parts.append(f"{to_bn_digits(hours)} ঘণ্টা")
    if mins > 0:
        parts.append(f"{to_bn_digits(mins)} মিনিট")
    if rem_s > 0 or not parts:
        parts.append(f"{to_bn_digits(rem_s)} সেকেন্ড")
    return " ".join(parts)


def _format_trim_short_bn(seconds: float) -> str:
    """বাটনের ভেতরের সংক্ষিপ্ত সময় ফরম্যাট (যেমন: বন্ধ, ৫সে., ১মি ১০সে.)"""
    sec = max(0.0, float(seconds or 0.0))
    if sec <= 0.05:
        return "বন্ধ"
    total_int = int(round(sec))
    if abs(sec - total_int) >= 0.05 and sec < 60.0:
        return f"{_format_num_bn(sec)}সে."
    hours = total_int // 3600
    mins = (total_int % 3600) // 60
    rem_s = total_int % 60
    parts: list[str] = []
    if hours > 0:
        parts.append(f"{to_bn_digits(hours)}ঘ")
    if mins > 0:
        parts.append(f"{to_bn_digits(mins)}মি")
    if rem_s > 0 or not parts:
        parts.append(f"{to_bn_digits(rem_s)}সে.")
    return " ".join(parts)


def _parse_trim_seconds(raw_text: str) -> Optional[float]:
    """
    ইউজারের দেওয়া যেকোনো সময় ফরম্যাটকে সেকেন্ডে রূপান্তর করে:
    - "0", "বন্ধ", "off" -> 0.0
    - "5", "10", "১০" -> 5.0, 10.0 সেকেন্ড
    - "1:10", "01:10", "1:02:10" -> 70.0, 3730.0 সেকেন্ড
    - "1m 10s", "1 min 10 sec", "১ মিনিট ১০ সেকেন্ড", "১০ সে." -> 70.0 সেকেন্ড
    """
    if not raw_text:
        return None
    trans = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
    s = raw_text.translate(trans).strip().lower()
    if not s:
        return None
    if s in {"0", "0s", "0sec", "off", "none", "no", "band", "বন্ধ", "না", "বাদ"}:
        return 0.0
    if s.startswith("-") or re.search(r"-\s*\d", s):
        return None

    # MM:SS বা HH:MM:SS ফরম্যাট
    if ":" in s and not re.search(r"[a-z\u0980-\u09ff]", s):
        parts = [p.strip() for p in s.split(":")]
        if len(parts) in {2, 3} and all(parts):
            try:
                nums = [float(p) for p in parts]
                if any(n < 0 for n in nums):
                    return None
                if len(nums) == 2:
                    total = nums[0] * 60.0 + nums[1]
                else:
                    total = nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
                return total if 0.0 <= total <= 14400.0 else None
            except ValueError:
                return None

    # একক-বিহীন শুধু সংখ্যা থাকলে সেকেন্ড হিসেবে ধরা হবে
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        val = float(s)
        return val if 0.0 <= val <= 14400.0 else None

    # ইউনিটসহ টেক্সট (ঘণ্টা/মিনিট/সেকেন্ড বা h/m/s)
    pattern = re.compile(
        r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|hr|h|ঘণ্টা|ঘন্টা|ঘ\.?|minutes?|mins?|min|m|মিনিট|মি\.?|seconds?|secs?|sec|s|সেকেন্ড|সে\.?)?"
    )
    matches = [(m.group(1), m.group(2) or "") for m in pattern.finditer(s) if m.group(1)]
    # কোনো অবৈধ বড় অংশ বাদে শুধু সংখ্যা ও চেনা ইউনিট আছে কিনা যাচাই
    cleaned = pattern.sub("", s)
    if re.search(r"[a-z0-9\u0980-\u09ff]", cleaned):
        return None
    if not matches:
        return None

    total_sec = 0.0
    for num_str, unit in matches:
        val = float(num_str)
        if unit in {"h", "hr", "hrs", "hour", "hours", "ঘণ্টা", "ঘন্টা", "ঘ", "ঘ."}:
            total_sec += val * 3600.0
        elif unit in {"m", "min", "mins", "minute", "minutes", "মিনিট", "মি", "মি."}:
            total_sec += val * 60.0
        else:
            total_sec += val

    return total_sec if 0.0 <= total_sec <= 14400.0 else None


def _parse_combo_trim(raw_text: str) -> Optional[tuple[float, float, float]]:
    """
    একসাথে ৩টি সময় (শুরু কাটা, শেষ কাটা, শেষ থেকে সামনে আনা) পার্স করে।
    উদাহরণ: "10, 1:00, 1:30" বা "0 1m 45s" বা "10 | 60 | 90"
    """
    if not raw_text:
        return None
    s = raw_text.strip()
    if any(sep in s for sep in (",", "|", "/", ";", "\n")):
        tokens = [t.strip() for t in re.split(r"[,|;/\n]+", s) if t.strip()]
    else:
        tokens = [t.strip() for t in s.split() if t.strip()]
    if len(tokens) != 3:
        return None
    vals: list[float] = []
    for tok in tokens:
        parsed = _parse_trim_seconds(tok)
        if parsed is None:
            return None
        vals.append(parsed)
    return vals[0], vals[1], vals[2]


def _build_trim_status_line(draft: JobDraft) -> str:
    st = max(0.0, float(draft.trim_start_sec or 0.0))
    en = max(0.0, float(draft.trim_end_sec or 0.0))
    mv = max(0.0, float(getattr(draft, "move_end_sec", 0.0) or 0.0))
    if st <= 0.05 and en <= 0.05 and mv <= 0.05:
        return ""
    mv_part = f" | `শেষ->সামনে {_format_trim_short_bn(mv)}`" if mv > 0.05 else ""
    return (
        f"\n✂️ **শুরু/শেষ কাটা:** `শুরু -{_format_trim_short_bn(st)}` | "
        f"`শেষ -{_format_trim_short_bn(en)}`{mv_part}"
    )


def _sync_auto_cut_mode(draft: JobDraft) -> None:
    """কাটিং টুল সবসময় সর্বোচ্চ দ্রুত আল্ট্রা-ফাস্ট (১-৫ সে.) মোডে রাখে (ম্যানুয়াল পরিবর্তন ছাড়া)"""
    if not draft.cut_fast_copy_manual:
        draft.cut_fast_copy = True


def _prune_stale_drafts(max_age_sec: float = 21600.0) -> None:
    """৬ ঘণ্টার বেশি পুরোনো ও শুরু না করা ড্রাফট পরিষ্কার করে"""
    now = time.time()
    stale = [k for k, d in drafts_by_msg.items() if (now - d.created_at) > max_age_sec]
    for k in stale:
        drafts_by_msg.pop(k, None)


def _get_user_pending_drafts(user_id: int) -> list[JobDraft]:
    """ইউজারের অপেক্ষমাণ সব ভিডিও ড্রাফট সময় অনুযায়ী রিটার্ন করে"""
    _prune_stale_drafts()
    items = [d for d in drafts_by_msg.values() if d.user_id == user_id]
    items.sort(key=lambda d: d.created_at)
    return items


def _get_active_draft(user_id: int) -> Optional[JobDraft]:
    """ইউজারের সর্বশেষ অ্যাক্টিভ ড্রাফট খুঁজে বের করে"""
    key = user_active_draft_key.get(user_id)
    if key and key in drafts_by_msg:
        return drafts_by_msg[key]
    pending = _get_user_pending_drafts(user_id)
    if pending:
        last_d = pending[-1]
        user_active_draft_key[user_id] = (last_d.chat_id, last_d.menu_msg_id)
        return last_d
    return None


def _get_user_active_jobs(user_id: int) -> list[tuple[str, dict]]:
    """ইউজারের বর্তমানে চলমান জবগুলোর তালিকা ফেরত দেয়"""
    return [(jid, info) for jid, info in active_jobs.items() if info.get("user_id") == user_id]


def _progress_interval_for_active() -> float:
    """একসাথে ৩-৪টি ভিডিও চললে টেলিগ্রাম FloodWait এড়াতে নিরাপদ আপডেট বিরতি হিসাব করে"""
    cnt = max(1, len(active_jobs))
    return max(config.PROGRESS_UPDATE_INTERVAL, cnt * 2.0)


# পাইরোগ্রাম ক্লায়েন্ট ইনিশিয়ালাইজেশন (একসাথে বহু ভিডিও ডাউনলোড ও আপলোডের জন্য উচ্চ কনকারেন্সি)
app = Client(
    name="video_editor_bot",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    workdir=config.BASE_DIR,
    workers=24,
    max_concurrent_transmissions=16,
)
# send_video যাতে স্বয়ংক্রিয়ভাবে আমাদের মাল্টি-সেশন fast_save_file ব্যবহার করে
app.save_file = types.MethodType(fast_save_file, app)


def is_authorized(user_id: Optional[int]) -> bool:
    """অনুমোদিত ইউজার যাচাই করে"""
    if not config.ALLOWED_USERS:
        return True
    return user_id in config.ALLOWED_USERS


def extract_video_meta(message: Message) -> tuple[bool, str, int, float]:
    """মেসেজে ভিডিও (বা ভিডিও ডকুমেন্ট) আছে কিনা এবং তার মেটাডাটা বের করে"""
    if message.video:
        v = message.video
        name = v.file_name or f"video_{message.id}.mp4"
        return True, name, v.file_size or 0, float(v.duration or 0)

    if message.document:
        d = message.document
        mime = d.mime_type or ""
        name = d.file_name or f"video_{message.id}.mp4"
        ext = os.path.splitext(name.lower())[1]
        if mime.startswith("video/") or ext in {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".ts"}:
            return True, name, d.file_size or 0, 0.0

    return False, "", 0, 0.0


def get_user_overlay_paths(user_id: int) -> tuple[str, str]:
    """ইউজারের নিজস্ব আপলোড করা PNG ওভারলে অথবা ডিফল্ট assets ফোল্ডারের পাথ ফেরত দেয়"""
    u_left = os.path.join(config.ASSETS_DIR, f"u_{user_id}_left.png")
    u_right = os.path.join(config.ASSETS_DIR, f"u_{user_id}_right.png")
    left_path = u_left if os.path.isfile(u_left) else config.LEFT_OVERLAY_PATH
    right_path = u_right if os.path.isfile(u_right) else config.RIGHT_OVERLAY_PATH
    return left_path, right_path


def get_overlay_status(user_id: int) -> tuple[bool, bool, str, str]:
    left_path, right_path = get_user_overlay_paths(user_id)
    return (
        os.path.isfile(left_path),
        os.path.isfile(right_path),
        left_path,
        right_path,
    )


def _find_fb_bgm_file(user_id: int) -> Optional[str]:
    prefix = f"u_{user_id}_bgm"
    try:
        for fname in os.listdir(config.ASSETS_DIR):
            if fname.startswith(prefix):
                full_p = os.path.join(config.ASSETS_DIR, fname)
                if os.path.isfile(full_p):
                    return full_p
    except OSError:
        pass
    return None


def _find_yt_bgm_file(user_id: int) -> Optional[str]:
    p = os.path.join(config.ASSETS_DIR, f"u_{user_id}_yt_bgm.m4a")
    return p if os.path.isfile(p) else None


def get_user_bgm_path(user_id: int) -> Optional[str]:
    """Facebook টুলের ব্যাকগ্রাউন্ড মিউজিক খুঁজে বের করে (না থাকলে YT-এ দেওয়া অডিও ব্যবহার করে)"""
    return _find_fb_bgm_file(user_id) or _find_yt_bgm_file(user_id)


def get_user_yt_ibg_paths(user_id: int) -> tuple[str, str]:
    """YouTube Copyright Tool এর IBG ভিডিও ও ফ্রেম লেআউট JSON পাথ ফেরত দেয়"""
    return (
        os.path.join(config.ASSETS_DIR, f"u_{user_id}_yt_ibg.mp4"),
        os.path.join(config.ASSETS_DIR, f"u_{user_id}_yt_ibg.json"),
    )


def get_user_yt_bgm_path(user_id: int) -> Optional[str]:
    """YouTube টুলের ব্যাকগ্রাউন্ড মিউজিক খুঁজে বের করে (না থাকলে FB-তে দেওয়া অডিও ব্যবহার করে)"""
    return _find_yt_bgm_file(user_id) or _find_fb_bgm_file(user_id)


def get_user_yt_cb_path(user_id: int) -> str:
    """ঐচ্ছিক Country Blocker Video পাথ ফেরত দেয়"""
    return os.path.join(config.ASSETS_DIR, f"u_{user_id}_yt_cb.mp4")


def get_user_yt_myvid_path(user_id: int) -> str:
    """ঐচ্ছিক My Video পাথ ফেরত দেয়"""
    return os.path.join(config.ASSETS_DIR, f"u_{user_id}_yt_myvid.mp4")


def get_user_tk_overlay_path(user_id: int) -> str:
    """TikTok টুলের উপরের ঐচ্ছিক ওভারলে ছবির পাথ ফেরত দেয়"""
    return os.path.join(config.ASSETS_DIR, f"u_{user_id}_tk_top.png")


def extract_audio_meta(message: Message) -> tuple[bool, str]:
    """মেসেজে অডিও, ভয়েস বা অডিও ডকুমেন্ট আছে কিনা যাচাই করে"""
    if message.audio:
        a = message.audio
        name = a.file_name or f"music_{message.id}.mp3"
        return True, name
    if message.voice:
        return True, f"voice_{message.id}.ogg"
    if message.document:
        d = message.document
        mime = d.mime_type or ""
        name = d.file_name or f"music_{message.id}.mp3"
        ext = os.path.splitext(name.lower())[1]
        if mime.startswith("audio/") or ext in ALLOWED_AUDIO_EXTS:
            return True, name
    return False, ""


def extract_image_meta(message: Message) -> tuple[bool, str]:
    """মেসেজে ছবি বা PNG ডকুমেন্ট আছে কিনা যাচাই করে"""
    if message.photo:
        return True, f"photo_{message.id}.png"
    if message.document:
        d = message.document
        mime = d.mime_type or ""
        name = d.file_name or f"overlay_{message.id}.png"
        ext = os.path.splitext(name.lower())[1]
        if mime.startswith("image/") or ext in {".png", ".webp", ".jpg", ".jpeg"}:
            return True, name
    return False, ""


def _yt_mode_label(mode: str) -> str:
    return {
        "middle": "ভিডিওর মাঝখানে",
        "before_2m": "শেষের ২ মিনিট আগে",
        "end": "ভিডিওর একদম লাস্টে",
        "outro": "ভিডিওর একদম লাস্টে",
        "intro": "শুরুতে (Intro)",
        "overlay": "হালকা ওভারলে",
        "frame2": "অপর ফ্রেমে",
    }.get(mode, mode)


def _voice_mode_label(mode: str, vocal_focus: bool = True) -> str:
    if not vocal_focus and mode == "off":
        return "বন্ধ ❌"
    return {
        "mcn": "MCN কপিরাইট-সেফ 🛡️",
        "disguise": "অপরিচিত ভয়েস (+10.5%) ✅",
        "deep": "গভীর ভয়েস (-10%) ✅",
        "sweet": "উঁচু ভয়েস (+13.5%) ✅",
        "light": "হালকা চেঞ্জ (+5.5%) ✅",
        "off": "ভোকাল ক্লিয়ার (মূল পিচ) ✅" if vocal_focus else "বন্ধ ❌",
    }.get(mode, "অপরিচিত ভয়েস (+10.5%) ✅")


def _zoom_mode_label(mode: str) -> str:
    return {
        "medium": "মাঝারি (জুম ইন-আউট) ✅",
        "strong": "জোরালো (জুম ইন-আউট) ✅",
        "light": "হালকা (জুম ইন-আউট) ✅",
        "off": "বন্ধ (মার্জিনসহ) ❌",
    }.get(mode, "মাঝারি (জুম ইন-আউট) ✅")


def _live_platform_label(platform: str) -> str:
    return {
        "fb": "📘 Facebook Live",
        "yt": "▶️ YouTube Live",
        "both": "🔥 Facebook + YouTube (একসাথে)",
    }.get(platform, "📘 Facebook Live")


def _live_quality_label(quality: str) -> str:
    return {
        "720p": "720p HD (2500k)",
        "1080p": "1080p Full HD (4200k)",
        "original": "Original Size (3000k)",
    }.get(quality, "720p HD (2500k)")


def _live_motion_label(motion: str) -> str:
    return {
        "roam": "চতুর্পাশে ঘোরাঘুরি 🔄",
        "marquee": "নিচ দিয়ে স্ক্রলিং ⬅️",
        "static": "স্থির (উপরে-বামে) 📌",
    }.get(motion, "চতুর্পাশে ঘোরাঘুরি 🔄")


def _clean_video_title(raw: str) -> str:
    text = (raw or "").strip()
    # Remove known video extensions
    for ext in (".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".ts"):
        if text.lower().endswith(ext):
            text = text[: -len(ext)].strip()
    # Remove any duplicate channel tag at the end
    tag = (config.CHANNEL_TAG or "@starjolsatv").strip()
    if tag and text.lower().endswith(tag.lower()):
        text = text[: -len(tag)].strip()
    # Replace underscores & illegal filename characters with clean spaces
    text = re.sub(r'[\\/:*?"<>|_]+', " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .-")
    return text or "Video"


def _build_branded_filename(raw_title: str, part_idx: int, total_parts: int) -> str:
    tag = (config.CHANNEL_TAG or "@starjolsatv").strip()
    clean = _clean_video_title(raw_title)
    part_suffix = f" Part {part_idx}" if total_parts > 1 else ""
    max_base = max(16, 120 - len(part_suffix) - len(tag) - 6)
    if len(clean) > max_base:
        clean = clean[:max_base].rstrip()
    return f"{clean}{part_suffix} {tag}.mp4"


def _build_stylish_caption(raw_title: str, part_idx: int, total_parts: int) -> str:
    tag = (config.CHANNEL_TAG or "@starjolsatv").strip()
    clean = _clean_video_title(raw_title)
    if total_parts > 1:
        return (
            f"✨ **{clean}** ✨\n"
            f"🎬 **পর্ব {to_bn_digits(part_idx)} / {to_bn_digits(total_parts)}**\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"📺 **{tag}**"
        )
    return (
        f"✨ **{clean}** ✨\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📺 **{tag}**"
    )


def build_setup_text_and_keyboard(draft: JobDraft) -> tuple[str, InlineKeyboardMarkup]:
    """ভিডিও এডিটিং টুল ও অপশন বাছাইয়ের জন্য মেসেজ এবং ইনলাইন বাটন তৈরি করে"""
    dur_str = format_duration(draft.tg_duration) if draft.tg_duration > 0 else "ডাউনলোডের পর জানা যাবে"

    # টুল সুইচার সারি (সকল ৬টি টুল — সবসময় সবার উপরে থাকবে)
    tool_row1 = [
        InlineKeyboardButton(
            f"📘 Facebook{' ✅' if draft.tool_mode == 'fb' else ''}",
            callback_data="set_tool:fb",
        ),
        InlineKeyboardButton(
            f"▶️ YouTube{' ✅' if draft.tool_mode == 'yt' else ''}",
            callback_data="set_tool:yt",
        ),
        InlineKeyboardButton(
            f"🎵 TikTok{' ✅' if draft.tool_mode == 'tk' else ''}",
            callback_data="set_tool:tk",
        ),
    ]
    tool_row2 = [
        InlineKeyboardButton(
            f"✨ হাইলাইট{' ✅' if draft.tool_mode == 'hl' else ''}",
            callback_data="set_tool:hl",
        ),
        InlineKeyboardButton(
            f"✂️ কাটিং টুল{' ✅' if draft.tool_mode == 'cut' else ''}",
            callback_data="set_tool:cut",
        ),
        InlineKeyboardButton(
            f"🔴 লাইভ স্ট্রিম{' ✅' if draft.tool_mode == 'live' else ''}",
            callback_data="set_tool:live",
        ),
    ]

    if draft.tool_mode == "yt":
        ibg_path, ibg_json = get_user_yt_ibg_paths(draft.user_id)
        has_ibg = os.path.isfile(ibg_path)
        layout = load_ibg_layout(ibg_json) if has_ibg else None
        if has_ibg and layout:
            fw_sample = (layout.x_split - layout.x_left) if draft.yt_side == "left" else (layout.x_right - layout.x_split)
            fh_sample = layout.y_bottom - layout.y_top
            ibg_status = f"✅ সেট করা আছে (`{layout.width}x{layout.height}` | ফ্রেম: `{fw_sample}x{fh_sample}`)"
        elif has_ibg:
            ibg_status = "✅ সেট করা আছে"
        else:
            ibg_status = "❌ দেওয়া হয়নি (আবশ্যক)"

        yt_bgm = get_user_yt_bgm_path(draft.user_id)
        yt_bgm_pct = int(round(draft.yt_bgm_volume * 100))
        if draft.yt_mix_bgm and yt_bgm:
            yt_bgm_status = f"✅ চালু (`{yt_bgm_pct}%` — আসল সাউন্ড + অটো-রিপিট)"
        elif yt_bgm:
            yt_bgm_status = "⏸️ বন্ধ (মিউজিক সেভ আছে)"
        else:
            yt_bgm_status = "⏸️ দেওয়া হয়নি (দিতে নিচের বাটনে চাপুন)"

        cb_path = get_user_yt_cb_path(draft.user_id)
        has_cb = os.path.isfile(cb_path)
        cb_status = f"✅ সেট আছে (`{_yt_mode_label(draft.yt_cb_mode)}`)" if has_cb else "⏸️ দেওয়া হয়নি (ঐচ্ছিক — স্কিপ হবে)"

        myvid_path = get_user_yt_myvid_path(draft.user_id)
        has_myvid = os.path.isfile(myvid_path)
        myvid_status = f"✅ সেট আছে (`{_yt_mode_label(draft.yt_myvid_mode)}`)" if has_myvid else "⏸️ দেওয়া হয়নি (ঐচ্ছিক — স্কিপ হবে)"

        if draft.yt_height <= 0:
            res_label = "অরিজিনাল IBG"
        elif draft.yt_height <= 540:
            res_label = f"{draft.yt_height}p (টার্বো স্পিড 🚀)"
        else:
            res_label = f"{draft.yt_height}p HD"
        side_label = "বাম ফ্রেম (Left)" if draft.yt_side == "left" else "ডান ফ্রেম (Right)"

        warn_note = "\n\n⚠️ **YouTube Copyright Tool শুরু করতে আগে একটি IBG ভিডিও দিন!**" if not has_ibg else ""

        text = (
            "▶️ **YouTube Copyright Tool সেটআপ**\n\n"
            f"📁 **মূল ভিডিও:** `{draft.file_name}`\n"
            f"📦 **সাইজ:** `{format_bytes(draft.file_size)}`\n"
            f"⏱️ **সময়কাল:** `{dur_str}`\n\n"
            f"🎞️ **IBG ভিডিও:** {ibg_status}\n"
            f"🧩 **বসানোর স্থান:** `{side_label}` *(ক্রপ ও জুম করে ফ্রেম পুরো ভরাবে)*\n"
            f"📐 **আউটপুট কোয়ালিটি:** `{res_label}`\n"
            f"⚡ **স্পিড:** `{draft.yt_speed:.2f}x`\n"
            f"🎵 **ব্যাকগ্রাউন্ড মিউজিক:** {yt_bgm_status}\n"
            f"🛡️ **Country Blocker Video:** {cb_status}\n"
            f"🎥 **My Video:** {myvid_status}\n"
            f"🎙️ **ভয়েস চেঞ্জ ও কপিরাইট সেফ:** `{_voice_mode_label(draft.yt_voice_mode, draft.yt_vocal_focus)}`\n"
            f"🔍 **জুম-ইন / জুম-আউট:** `{_zoom_mode_label(draft.yt_zoom_mode)}`\n"
            f"✂️ **MCN এজ ক্রপ:** {'✅ চালু' if draft.yt_mcn_crop else '⏸️ বন্ধ'} | "
            f"🪞 **মিরর:** {'✅ চালু' if draft.yt_mirror else '⏸️ বন্ধ'}"
            f"{_build_trim_status_line(draft)}"
            f"{warn_note}\n\n"
            "প্রয়োজনীয় ফাইল ও সেটিংস ঠিক করে **এডিটিং শুরু করুন** চাপুন:"
        )

        res_row = [
            InlineKeyboardButton(f"🚀 480p{' ✅' if draft.yt_height == 480 else ''}", callback_data="yt_res:480"),
            InlineKeyboardButton(f"⚡ 720p{' ✅' if draft.yt_height == 720 else ''}", callback_data="yt_res:720"),
            InlineKeyboardButton(f"📺 1080p{' ✅' if draft.yt_height == 1080 else ''}", callback_data="yt_res:1080"),
            InlineKeyboardButton(f"🔄 মূল{' ✅' if draft.yt_height <= 0 else ''}", callback_data="yt_res:0"),
        ]
        side_speed_row = [
            InlineKeyboardButton(f"⬅️ বাম ফ্রেম{' ✅' if draft.yt_side == 'left' else ''}", callback_data="yt_side:left"),
            InlineKeyboardButton(f"➡️ ডান ফ্রেম{' ✅' if draft.yt_side == 'right' else ''}", callback_data="yt_side:right"),
            InlineKeyboardButton(f"⚡ স্পিড: {draft.yt_speed:.2f}x", callback_data="yt_cycle_speed"),
        ]
        ibg_row = [
            InlineKeyboardButton(
                "🎞️ IBG ভিডিও বদলান" if has_ibg else "🎞️ IBG ভিডিও দিন (আবশ্যক) ❗",
                callback_data="ask_yt:ibg",
            ),
        ]

        if yt_bgm:
            yt_bgm_row = [
                InlineKeyboardButton(
                    f"🎵 মিউজিক মিক্স: {'চালু ✅' if draft.yt_mix_bgm else 'বন্ধ ❌'}",
                    callback_data="yt_toggle_bgm",
                ),
                InlineKeyboardButton("🎶 মিউজিক বদলান", callback_data="ask_yt:yt_bgm"),
            ]
        else:
            yt_bgm_row = [
                InlineKeyboardButton("🎵 ব্যাকগ্রাউন্ড মিউজিক দিন ➕", callback_data="ask_yt:yt_bgm"),
            ]

        rows = [tool_row1, tool_row2, res_row, side_speed_row, ibg_row, yt_bgm_row]

        if draft.yt_mix_bgm and yt_bgm:
            vol_row = [
                InlineKeyboardButton(
                    f"🔊 {int(round(vol * 100))}%{' ✅' if abs(draft.yt_bgm_volume - vol) < 0.005 else ''}",
                    callback_data=f"yt_bgm_vol:{vol}",
                )
                for vol in config.BGM_VOLUME_OPTIONS
            ]
            rows.append(vol_row)

        if has_cb:
            cb_row = [
                InlineKeyboardButton(f"🛡️ CB: {_yt_mode_label(draft.yt_cb_mode)}", callback_data="yt_cycle_cb"),
                InlineKeyboardButton("🔄 বদলান", callback_data="ask_yt:cb"),
                InlineKeyboardButton("🗑️ সরান", callback_data="clear_yt:cb"),
            ]
            rows.append(cb_row)
            rows.append([
                InlineKeyboardButton(
                    f"মাঝখানে{' ✅' if draft.yt_cb_mode == 'middle' else ''}",
                    callback_data="yt_cb_pos:middle",
                ),
                InlineKeyboardButton(
                    f"শেষের ২মি আগে{' ✅' if draft.yt_cb_mode == 'before_2m' else ''}",
                    callback_data="yt_cb_pos:before_2m",
                ),
                InlineKeyboardButton(
                    f"একদম লাস্টে{' ✅' if draft.yt_cb_mode == 'end' else ''}",
                    callback_data="yt_cb_pos:end",
                ),
            ])
        else:
            rows.append([
                InlineKeyboardButton("🛡️ Country Blocker Video দিন (ঐচ্ছিক)", callback_data="ask_yt:cb"),
            ])

        if has_myvid:
            myvid_row = [
                InlineKeyboardButton(f"🎥 MyVid: {_yt_mode_label(draft.yt_myvid_mode)}", callback_data="yt_cycle_myvid"),
                InlineKeyboardButton("🔄 বদলান", callback_data="ask_yt:myvid"),
                InlineKeyboardButton("🗑️ সরান", callback_data="clear_yt:myvid"),
            ]
            rows.append(myvid_row)
            rows.append([
                InlineKeyboardButton(
                    f"মাঝখানে{' ✅' if draft.yt_myvid_mode == 'middle' else ''}",
                    callback_data="yt_myvid_pos:middle",
                ),
                InlineKeyboardButton(
                    f"শেষের ২মি আগে{' ✅' if draft.yt_myvid_mode == 'before_2m' else ''}",
                    callback_data="yt_myvid_pos:before_2m",
                ),
                InlineKeyboardButton(
                    f"একদম লাস্টে{' ✅' if draft.yt_myvid_mode in {'end', 'outro'} else ''}",
                    callback_data="yt_myvid_pos:end",
                ),
            ])
        else:
            rows.append([
                InlineKeyboardButton("🎥 My Video দিন (ঐচ্ছিক)", callback_data="ask_yt:myvid"),
            ])

        rows.append([
            InlineKeyboardButton(
                f"🎙️ অডিও: {_voice_mode_label(draft.yt_voice_mode, draft.yt_vocal_focus)}",
                callback_data="yt_toggle_vocal",
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                f"🔍 জুম: {_zoom_mode_label(draft.yt_zoom_mode)}",
                callback_data="yt_toggle_zoom",
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                f"✂️ MCN ক্রপ: {'চালু ✅' if draft.yt_mcn_crop else 'বন্ধ ❌'}",
                callback_data="yt_toggle_mcn_crop",
            ),
            InlineKeyboardButton(
                f"🪞 মিরর: {'চালু ✅' if draft.yt_mirror else 'বন্ধ ❌'}",
                callback_data="yt_toggle_mirror",
            ),
        ])

        rows.append([
            InlineKeyboardButton(
                f"⏩ শুরু: {_format_trim_short_bn(draft.trim_start_sec)}",
                callback_data="ask_trim:start",
            ),
            InlineKeyboardButton(
                f"⏪ শেষ: {_format_trim_short_bn(draft.trim_end_sec)}",
                callback_data="ask_trim:end",
            ),
            InlineKeyboardButton(
                f"🔁 সামনে: {_format_trim_short_bn(draft.move_end_sec)}",
                callback_data="ask_trim:move_end",
            ),
        ])

        start_label = "✅ এডিটিং শুরু করুন" if has_ibg else "🎞️ আগে IBG ভিডিও দিন"
        rows.append([
            InlineKeyboardButton(start_label, callback_data="start_job"),
            InlineKeyboardButton("❌ বাতিল", callback_data="cancel_draft"),
        ])
        pending_count = len(_get_user_pending_drafts(draft.user_id))
        if pending_count >= 2:
            rows.append([
                InlineKeyboardButton(
                    f"🚀 সব শুরু করুন ({pending_count}টি)",
                    callback_data="start_all_jobs",
                ),
                InlineKeyboardButton(
                    "📋 সেটিংস সব কার্ডে দিন",
                    callback_data="sync_draft_settings",
                ),
            ])
        return text, InlineKeyboardMarkup(rows)

    # ==========================================
    # TikTok 9:16 এডিটিং টুল (উপরে ঐচ্ছিক ওভারলে + মাঝখানে ভিডিও + নিচে স্টাইলিশ লেখা)
    # ==========================================
    if draft.tool_mode == "tk":
        tk_ov_path = get_user_tk_overlay_path(draft.user_id)
        has_tk_ov = os.path.isfile(tk_ov_path)
        tk_split_lbl = (
            "পুরো ভিডিও (একসাথে)"
            if not draft.tk_split_minutes
            else f"প্রতি {draft.tk_split_minutes} মিনিট পরপর (পার্ট বাই পার্ট)"
        )
        if draft.tk_use_overlay and has_tk_ov:
            tk_ov_status = "✅ চালু (উপরের ওভারলে ছবি সেট আছে)"
        elif draft.tk_use_overlay and not has_tk_ov:
            tk_ov_status = "⏸️ ছবি দেওয়া হয়নি *(ওভারলে ছাড়া কালো থাকবে অথবা ছবি দিন)*"
        else:
            tk_ov_status = "⏸️ বন্ধ (ওভারলে ছাড়াই এডিট হবে)"

        if draft.tk_use_text:
            date_note = f" | 📅 `{_today_bd_date()}`" if draft.tk_show_date else ""
            tk_txt_status = f"✅ চালু (`{draft.tk_title_text}`{date_note})"
        else:
            tk_txt_status = "⏸️ বন্ধ (লেখা ছাড়াই এডিট হবে)"
        tk_bgm = get_user_bgm_path(draft.user_id)
        if draft.tk_mix_bgm and tk_bgm:
            tk_bgm_status = f"✅ চালু (`{int(round(draft.tk_bgm_volume * 100))}%` — অটো-রিপিট)"
        elif tk_bgm:
            tk_bgm_status = "⏸️ বন্ধ (মিউজিক সেভ আছে)"
        else:
            tk_bgm_status = "⏸️ দেওয়া হয়নি (ঐচ্ছিক)"

        tk_res_lbl = f"{draft.tk_width}x{(int(round(draft.tk_width * 16 / 9)) // 2) * 2} (9:16)"

        text = (
            "🎵 **TikTok 9:16 ভিডিও এডিটিং সেটআপ**\n\n"
            f"📁 **ফাইল:** `{draft.file_name}`\n"
            f"📦 **সাইজ:** `{format_bytes(draft.file_size)}` | ⏱️ **সময়কাল:** `{dur_str}`\n\n"
            "🧩 **লেআউট:** উপরে ঐচ্ছিক ওভারলে · মাঝখানে মূল ভিডিও · নিচে স্টাইলিশ লেখা\n"
            f"📐 **ক্যানভাস:** `{tk_res_lbl}` | ⚡ **স্পিড:** `{draft.tk_speed:.2f}x`\n"
            f"✂️ **পার্ট কাটার নিয়ম:** `{tk_split_lbl}`\n"
            f"🖼️ **উপরের ওভারলে:** {tk_ov_status}\n"
            f"📝 **নিচের লেখা:** {tk_txt_status}\n"
            f"🎵 **ব্যাকগ্রাউন্ড মিউজিক:** {tk_bgm_status}\n"
            f"🎙️ **ভয়েস চেঞ্জ:** `{_voice_mode_label(draft.tk_voice_mode, draft.tk_vocal_focus)}`\n"
            f"🔍 **জুম:** `{_zoom_mode_label(draft.tk_zoom_mode)}` | "
            f"🪞 **মিরর:** {'✅ চালু' if draft.tk_mirror else '⏸️ বন্ধ'}"
            f"{_build_trim_status_line(draft)}\n\n"
            "ওভারলে ও লেখা **সহ** বা **ছাড়া** আপনার পছন্দমতো অপশন বেছে **এডিটিং শুরু করুন** চাপুন:"
        )

        res_row = [
            InlineKeyboardButton(f"🚀 540p{' ✅' if draft.tk_width <= 540 else ''}", callback_data="tk_res:540"),
            InlineKeyboardButton(f"⚡ 720p{' ✅' if 540 < draft.tk_width <= 720 else ''}", callback_data="tk_res:720"),
            InlineKeyboardButton(f"📺 1080p{' ✅' if draft.tk_width >= 1080 else ''}", callback_data="tk_res:1080"),
        ]
        split_row1 = [
            InlineKeyboardButton(f"পুরো ভিডিও{' ✅' if not draft.tk_split_minutes else ''}", callback_data="tk_split:0"),
            InlineKeyboardButton(f"১ মি.{' ✅' if draft.tk_split_minutes == 1 else ''}", callback_data="tk_split:1"),
            InlineKeyboardButton(f"২ মি.{' ✅' if draft.tk_split_minutes == 2 else ''}", callback_data="tk_split:2"),
            InlineKeyboardButton(f"৩ মি.{' ✅' if draft.tk_split_minutes == 3 else ''}", callback_data="tk_split:3"),
        ]
        tk_custom_mark = " ✅" if (draft.tk_split_minutes and draft.tk_split_minutes not in [1, 2, 3, 5, 10]) else ""
        split_row2 = [
            InlineKeyboardButton(f"৫ মি.{' ✅' if draft.tk_split_minutes == 5 else ''}", callback_data="tk_split:5"),
            InlineKeyboardButton(f"১০ মি.{' ✅' if draft.tk_split_minutes == 10 else ''}", callback_data="tk_split:10"),
            InlineKeyboardButton(f"কাস্টম মিনিট ✏️{tk_custom_mark}", callback_data="tk_ask_split"),
        ]
        ov_row = [
            InlineKeyboardButton(
                f"🖼️ ওভারলে: {'চালু ✅' if draft.tk_use_overlay else 'ছাড়া ❌'}",
                callback_data="tk_toggle_ov",
            ),
            InlineKeyboardButton("📤 ওভারলে ছবি দিন" if not has_tk_ov else "🔄 ছবি বদলান", callback_data="tk_ask_ov"),
        ]
        if has_tk_ov:
            ov_row.append(InlineKeyboardButton("🗑️ সরান", callback_data="tk_clear_ov"))

        txt_row = [
            InlineKeyboardButton(
                f"📝 লেখা: {'চালু ✅' if draft.tk_use_text else 'ছাড়া ❌'}",
                callback_data="tk_toggle_txt",
            ),
            InlineKeyboardButton("✏️ লেখা বদলান", callback_data="tk_ask_txt"),
            InlineKeyboardButton(
                f"📅 তারিখ: {'চালু ✅' if draft.tk_show_date else 'বন্ধ ❌'}",
                callback_data="tk_toggle_date",
            ),
        ]
        if tk_bgm:
            bgm_row = [
                InlineKeyboardButton(f"🎵 মিউজিক: {'চালু ✅' if draft.tk_mix_bgm else 'বন্ধ ❌'}", callback_data="tk_toggle_bgm"),
                InlineKeyboardButton("🎶 বদলান", callback_data="tk_ask_bgm"),
            ]
        else:
            bgm_row = [
                InlineKeyboardButton("🎵 ব্যাকগ্রাউন্ড মিউজিক দিন ➕", callback_data="tk_ask_bgm"),
            ]

        rows = [tool_row1, tool_row2, res_row, split_row1, split_row2, ov_row, txt_row, bgm_row]
        if draft.tk_mix_bgm and tk_bgm:
            rows.append([
                InlineKeyboardButton(
                    f"🔊 {int(round(vol * 100))}%{' ✅' if abs(draft.tk_bgm_volume - vol) < 0.005 else ''}",
                    callback_data=f"tk_bgm_vol:{vol}",
                )
                for vol in config.BGM_VOLUME_OPTIONS
            ])
        rows.append([
            InlineKeyboardButton(f"⚡ স্পিড: {draft.tk_speed:.2f}x", callback_data="tk_cycle_sp"),
            InlineKeyboardButton(f"🪞 মিরর: {'চালু ✅' if draft.tk_mirror else 'বন্ধ ❌'}", callback_data="tk_toggle_mr"),
        ])
        rows.append([
            InlineKeyboardButton(
                f"🎙️ ভয়েস: {_voice_mode_label(draft.tk_voice_mode, draft.tk_vocal_focus)}",
                callback_data="tk_toggle_vo",
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                f"🔍 জুম: {_zoom_mode_label(draft.tk_zoom_mode)}",
                callback_data="tk_toggle_zm",
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                f"⏩ শুরু: {_format_trim_short_bn(draft.trim_start_sec)}",
                callback_data="ask_trim:start",
            ),
            InlineKeyboardButton(
                f"⏪ শেষ: {_format_trim_short_bn(draft.trim_end_sec)}",
                callback_data="ask_trim:end",
            ),
            InlineKeyboardButton(
                f"🔁 সামনে: {_format_trim_short_bn(draft.move_end_sec)}",
                callback_data="ask_trim:move_end",
            ),
        ])
        rows.append([
            InlineKeyboardButton("✅ এডিটিং শুরু করুন", callback_data="start_job"),
            InlineKeyboardButton("❌ বাতিল", callback_data="cancel_draft"),
        ])
        pending_count = len(_get_user_pending_drafts(draft.user_id))
        if pending_count >= 2:
            rows.append([
                InlineKeyboardButton(f"🚀 সব শুরু করুন ({pending_count}টি)", callback_data="start_all_jobs"),
                InlineKeyboardButton("📋 সেটিংস সব কার্ডে দিন", callback_data="sync_draft_settings"),
            ])
        return text, InlineKeyboardMarkup(rows)

    # ==========================================
    # Facebook স্মার্ট হাইলাইট টুল (৩/৪/৫/১০ মিনিট)
    # ==========================================
    if draft.tool_mode == "hl":
        has_left, has_right, _, _ = get_overlay_status(draft.user_id)
        hl_bgm = get_user_bgm_path(draft.user_id)
        style_label = "📘 Facebook ১:১ স্কয়ার" if draft.hl_style == "fb" else "🎬 অরিজিনাল ফ্রেম"
        if draft.hl_style == "fb":
            ov_status = (
                f"{'✅ চালু' if draft.hl_use_overlays else '⏸️ বন্ধ'} "
                f"(`বাম {'✅' if has_left else 'খালি'} | ডান {'✅' if has_right else 'খালি'}`)"
            )
            txt_status = f"✅ চালু (`{draft.hl_title_text}`)" if draft.hl_use_text else "⏸️ বন্ধ"
        else:
            ov_status = "অরিজিনাল স্ক্রিন মোডে প্রযোজ্য নয়"
            txt_status = "অরিজিনাল স্ক্রিন মোডে প্রযোজ্য নয়"

        if draft.hl_mix_bgm and hl_bgm:
            hl_bgm_status = f"✅ চালু (`{int(round(draft.hl_bgm_volume * 100))}%`)"
        elif hl_bgm:
            hl_bgm_status = "⏸️ বন্ধ (মিউজিক সেভ আছে)"
        else:
            hl_bgm_status = "⏸️ দেওয়া হয়নি (ঐচ্ছিক)"

        text = (
            "✨ **Facebook স্মার্ট ভিডিও হাইলাইট সেটআপ**\n\n"
            f"📁 **ফাইল:** `{draft.file_name}`\n"
            f"📦 **সাইজ:** `{format_bytes(draft.file_size)}` | ⏱️ **মূল সময়কাল:** `{dur_str}`\n\n"
            "🧠 **কাজের ধরন:** বট পুরো ভিডিওর অডিও ও অ্যাকশন বিশ্লেষণ করে সবচেয়ে ইন্টারেস্টিং অংশগুলো কেটে নিয়ে একটি হাইলাইট ভিডিও বানাবে।\n"
            f"⏱️ **হাইলাইট দৈর্ঘ্য:** `{draft.hl_minutes} মিনিট`\n"
            f"🎨 **ফ্রেম স্টাইল:** `{style_label}` (`{draft.hl_canvas_size}p`)\n"
            f"🖼️ **PNG ওভারলে:** {ov_status}\n"
            f"📝 **উপরের লেখা:** {txt_status}\n"
            f"🎵 **ব্যাকগ্রাউন্ড মিউজিক:** {hl_bgm_status}\n"
            f"🎙️ **ভয়েস চেঞ্জ:** `{_voice_mode_label(draft.hl_voice_mode, draft.hl_vocal_focus)}` | "
            f"🔍 **জুম:** `{_zoom_mode_label(draft.hl_zoom_mode)}`\n"
            f"⚡ **স্পিড:** `{draft.hl_speed:.2f}x` | 🪞 **মিরর:** {'✅ চালু' if draft.hl_mirror else '⏸️ বন্ধ'}\n\n"
            "পছন্দের হাইলাইট দৈর্ঘ্য ও স্টাইল বেছে **হাইলাইট তৈরি করুন** চাপুন:"
        )

        dur_row = [
            InlineKeyboardButton(
                f"{m} মিনিট{' ✅' if draft.hl_minutes == m else ''}",
                callback_data=f"hl_dur:{m}",
            )
            for m in config.HL_DURATION_OPTIONS
        ]
        style_row = [
            InlineKeyboardButton(f"📘 FB ১:১ ফ্রেম{' ✅' if draft.hl_style == 'fb' else ''}", callback_data="hl_style:fb"),
            InlineKeyboardButton(f"🎬 অরিজিনাল ফ্রেম{' ✅' if draft.hl_style == 'raw' else ''}", callback_data="hl_style:raw"),
        ]
        res_row = [
            InlineKeyboardButton(f"🚀 540p{' ✅' if draft.hl_canvas_size <= 540 else ''}", callback_data="hl_res:540"),
            InlineKeyboardButton(f"⚡ 720p{' ✅' if 540 < draft.hl_canvas_size <= 720 else ''}", callback_data="hl_res:720"),
            InlineKeyboardButton(f"📺 1080p{' ✅' if draft.hl_canvas_size >= 1080 else ''}", callback_data="hl_res:1080"),
        ]
        rows = [tool_row1, tool_row2, dur_row, style_row, res_row]
        if draft.hl_style == "fb":
            rows.append([
                InlineKeyboardButton(f"🖼️ ওভারলে: {'চালু ✅' if draft.hl_use_overlays else 'ছাড়া ❌'}", callback_data="hl_toggle_ov"),
                InlineKeyboardButton(f"📝 লেখা: {'চালু ✅' if draft.hl_use_text else 'ছাড়া ❌'}", callback_data="hl_toggle_txt"),
                InlineKeyboardButton("✏️ লেখা বদলান", callback_data="hl_ask_txt"),
            ])
        if hl_bgm:
            rows.append([
                InlineKeyboardButton(f"🎵 মিউজিক: {'চালু ✅' if draft.hl_mix_bgm else 'বন্ধ ❌'}", callback_data="hl_toggle_bgm"),
                InlineKeyboardButton("🎶 বদলান", callback_data="hl_ask_bgm"),
            ])
        else:
            rows.append([
                InlineKeyboardButton("🎵 ব্যাকগ্রাউন্ড মিউজিক দিন ➕", callback_data="hl_ask_bgm"),
            ])
        if draft.hl_mix_bgm and hl_bgm:
            rows.append([
                InlineKeyboardButton(
                    f"🔊 {int(round(vol * 100))}%{' ✅' if abs(draft.hl_bgm_volume - vol) < 0.005 else ''}",
                    callback_data=f"hl_bgm_vol:{vol}",
                )
                for vol in config.BGM_VOLUME_OPTIONS
            ])
        rows.append([
            InlineKeyboardButton(f"⚡ স্পিড: {draft.hl_speed:.2f}x", callback_data="hl_cycle_sp"),
            InlineKeyboardButton(f"🪞 মিরর: {'চালু ✅' if draft.hl_mirror else 'বন্ধ ❌'}", callback_data="hl_toggle_mr"),
        ])
        rows.append([
            InlineKeyboardButton(f"🎙️ ভয়েস: {_voice_mode_label(draft.hl_voice_mode, draft.hl_vocal_focus)}", callback_data="hl_toggle_vo"),
        ])
        rows.append([
            InlineKeyboardButton(f"🔍 জুম: {_zoom_mode_label(draft.hl_zoom_mode)}", callback_data="hl_toggle_zm"),
        ])
        rows.append([
            InlineKeyboardButton("✨ হাইলাইট তৈরি করুন", callback_data="start_job"),
            InlineKeyboardButton("❌ বাতিল", callback_data="cancel_draft"),
        ])
        pending_count = len(_get_user_pending_drafts(draft.user_id))
        if pending_count >= 2:
            rows.append([
                InlineKeyboardButton(f"🚀 সব শুরু করুন ({pending_count}টি)", callback_data="start_all_jobs"),
                InlineKeyboardButton("📋 সেটিংস সব কার্ডে দিন", callback_data="sync_draft_settings"),
            ])
        return text, InlineKeyboardMarkup(rows)

    # ==========================================
    # ডেডিকেটেড ভিডিও কাটিং ও শুরু/শেষ ট্রিম টুল
    # ==========================================
    if draft.tool_mode == "cut":
        fast_label = (
            "⚡ আল্ট্রা-ফাস্ট কপি (-c copy • ≤৫ সে.)"
            if draft.cut_fast_copy
            else "🎯 ফুল রি-এনকোড (ফ্রেম-বাই-ফ্রেম)"
        )
        trim_st = max(0.0, float(draft.trim_start_sec or 0.0))
        trim_en = max(0.0, float(draft.trim_end_sec or 0.0))
        move_end = max(0.0, float(draft.move_end_sec or 0.0))
        kept_est_note = ""
        if draft.tg_duration > 0:
            kept_est = draft.tg_duration - trim_st - trim_en
            if kept_est < 1.0:
                kept_est_note = "\n⚠️ **সতর্কতা:** শুরু ও শেষ থেকে এত বেশি বাদ দিলে ভিডিওতে আর কিছু বাকি থাকবে না!"
            elif move_end > 0.05 and move_end >= kept_est - 0.5:
                kept_est_note = "\n⚠️ **সতর্কতা:** শেষ থেকে সামনে আনার সময় বাকি ভিডিওর চেয়ে কম হতে হবে!"
            elif trim_st > 0.05 or trim_en > 0.05 or move_end > 0.05:
                order_note = (
                    f" (`{_format_trim_short_bn(move_end)}` সামনে + `{_format_trim_short_bn(kept_est - move_end)}` পরে)"
                    if move_end > 0.05
                    else ""
                )
                kept_est_note = f"\n🎬 **কাটার পর মোট দৈর্ঘ্য:** `{format_duration(kept_est)}`{order_note}"

        if draft.cut_minutes and draft.cut_minutes > 0:
            if draft.tg_duration > 0:
                kept_for_est = max(0.0, draft.tg_duration - trim_st - trim_en)
                est_parts = max(1, math.ceil(kept_for_est / (draft.cut_minutes * 60))) if kept_for_est >= 1.0 else None
            else:
                est_parts = None
            est_note = f" (আনুমানিক `{est_parts}`টি পার্ট)" if est_parts else ""
            cut_split_lbl = f"প্রতি {draft.cut_minutes} মিনিট করে পার্ট{est_note}"
        else:
            cut_split_lbl = "পুরো বাকি অংশ একসাথে (ভাগ ছাড়া)"

        text = (
            "✂️ **ভিডিও কাটিং ও ট্রিম টুল (শুরু/শেষ কাটা + শেষ থেকে সামনে আনা)**\n\n"
            f"📁 **ফাইল:** `{draft.file_name}`\n"
            f"📦 **সাইজ:** `{format_bytes(draft.file_size)}` | ⏱️ **সময়কাল:** `{dur_str}`\n\n"
            f"⏩ **শুরু থেকে কাটা (বাদ যাবে):** `{_format_trim_bn(trim_st)}`\n"
            f"⏪ **শেষ থেকে কাটা (বাদ যাবে):** `{_format_trim_bn(trim_en)}`\n"
            f"🔁 **শেষ থেকে কেটে সামনে আনবে:** `{_format_trim_bn(move_end)}`{kept_est_note}\n"
            f"✂️ **পার্ট করার নিয়ম:** `{cut_split_lbl}`\n"
            f"⚙️ **কাটিং মোড:** `{fast_label}`\n\n"
            "শুরু ও শেষ থেকে ইচ্ছামতো কেটে, চাইলে শেষের অংশ সামনে এনে একবারে প্রসেস করুন:"
        )

        st_custom = trim_st > 0.05 and all(abs(trim_st - p) >= 0.05 for p in (5.0, 10.0, 30.0))
        start_trim_row = [
            InlineKeyboardButton(f"শুরু: বন্ধ{' ✅' if trim_st <= 0.05 else ''}", callback_data="trim_start:0"),
            InlineKeyboardButton(f"৫সে.{' ✅' if abs(trim_st - 5.0) < 0.05 else ''}", callback_data="trim_start:5"),
            InlineKeyboardButton(f"১০সে.{' ✅' if abs(trim_st - 10.0) < 0.05 else ''}", callback_data="trim_start:10"),
            InlineKeyboardButton(f"৩০সে.{' ✅' if abs(trim_st - 30.0) < 0.05 else ''}", callback_data="trim_start:30"),
            InlineKeyboardButton(f"কাস্টম ✏️{' ✅' if st_custom else ''}", callback_data="ask_trim:start"),
        ]

        en_custom = trim_en > 0.05 and all(abs(trim_en - p) >= 0.05 for p in (10.0, 30.0, 70.0))
        end_trim_row = [
            InlineKeyboardButton(f"শেষ: বন্ধ{' ✅' if trim_en <= 0.05 else ''}", callback_data="trim_end:0"),
            InlineKeyboardButton(f"১০সে.{' ✅' if abs(trim_en - 10.0) < 0.05 else ''}", callback_data="trim_end:10"),
            InlineKeyboardButton(f"৩০সে.{' ✅' if abs(trim_en - 30.0) < 0.05 else ''}", callback_data="trim_end:30"),
            InlineKeyboardButton(f"১মি১০সে.{' ✅' if abs(trim_en - 70.0) < 0.05 else ''}", callback_data="trim_end:70"),
            InlineKeyboardButton(f"কাস্টম ✏️{' ✅' if en_custom else ''}", callback_data="ask_trim:end"),
        ]

        mv_custom = move_end > 0.05 and all(abs(move_end - p) >= 0.05 for p in (30.0, 60.0, 120.0))
        move_end_row = [
            InlineKeyboardButton(f"সামনে: বন্ধ{' ✅' if move_end <= 0.05 else ''}", callback_data="move_end:0"),
            InlineKeyboardButton(f"৩০সে.{' ✅' if abs(move_end - 30.0) < 0.05 else ''}", callback_data="move_end:30"),
            InlineKeyboardButton(f"১মি.{' ✅' if abs(move_end - 60.0) < 0.05 else ''}", callback_data="move_end:60"),
            InlineKeyboardButton(f"২মি.{' ✅' if abs(move_end - 120.0) < 0.05 else ''}", callback_data="move_end:120"),
            InlineKeyboardButton(f"কাস্টম ✏️{' ✅' if mv_custom else ''}", callback_data="ask_trim:move_end"),
        ]

        combo_trim_row = [
            InlineKeyboardButton("✏️ একসাথে সব ম্যানুয়াল দিন (শুরু | শেষ | সামনে)", callback_data="ask_trim:combo"),
        ]

        cut_row1 = [
            InlineKeyboardButton(f"পুরো বাকি{' ✅' if not draft.cut_minutes else ''}", callback_data="cut_min:0"),
        ] + [
            InlineKeyboardButton(f"{m} মি.{' ✅' if draft.cut_minutes == m else ''}", callback_data=f"cut_min:{m}")
            for m in [2, 3, 5]
        ]
        cut_custom_mark = " ✅" if (draft.cut_minutes and draft.cut_minutes not in config.CUT_SPLIT_OPTIONS) else ""
        cut_row2 = [
            InlineKeyboardButton(f"{m} মি.{' ✅' if draft.cut_minutes == m else ''}", callback_data=f"cut_min:{m}")
            for m in [10, 15, 20, 30]
        ] + [
            InlineKeyboardButton(f"কাস্টম ✏️{cut_custom_mark}", callback_data="cut_ask_min"),
        ]
        mode_row = [
            InlineKeyboardButton(f"⚙️ মোড: {fast_label}", callback_data="cut_toggle_fast"),
        ]
        rows = [
            tool_row1,
            tool_row2,
            start_trim_row,
            end_trim_row,
            move_end_row,
            combo_trim_row,
            cut_row1,
            cut_row2,
            mode_row,
            [
                InlineKeyboardButton("✂️ কাটিং শুরু করুন", callback_data="start_job"),
                InlineKeyboardButton("❌ বাতিল", callback_data="cancel_draft"),
            ],
        ]
        pending_count = len(_get_user_pending_drafts(draft.user_id))
        if pending_count >= 2:
            rows.append([
                InlineKeyboardButton(f"🚀 সব শুরু করুন ({pending_count}টি)", callback_data="start_all_jobs"),
                InlineKeyboardButton("📋 সেটিংস সব কার্ডে দিন", callback_data="sync_draft_settings"),
            ])
        return text, InlineKeyboardMarkup(rows)

    # ==========================================
    # লাইভ স্ট্রিমিং টুল (Facebook Live / YouTube Live / Both RTMP)
    # ==========================================
    if draft.tool_mode == "live":
        keys = load_live_keys(draft.user_id)
        fb_status = f"✅ `{mask_stream_key(keys['fb'])}`" if keys["fb"] else "❌ দেওয়া হয়নি"
        yt_status = f"✅ `{mask_stream_key(keys['yt'])}`" if keys["yt"] else "❌ দেওয়া হয়নি"
        logo_exists = os.path.isfile(get_live_logo_path(draft.user_id))
        logo_status = (
            "✅ চালু (লোগো সেভ আছে)" if (draft.live_use_logo and logo_exists)
            else ("⏸️ বন্ধ (লোগো সেভ আছে)" if logo_exists else "❌ লোগো দেওয়া হয়নি")
        )
        if draft.live_use_text and draft.live_text.strip():
            txt_preview = draft.live_text.strip().replace("\n", " ")[:36]
            text_status = f"✅ `{txt_preview}` ({_live_motion_label(draft.live_text_motion)})"
        elif draft.live_use_text:
            text_status = "⚠️ চালু আছে, কিন্তু লেখা দেওয়া হয়নি"
        else:
            text_status = "⏸️ বন্ধ"

        loop_label = "🔁 চালু (একটানা চলবে)" if draft.live_loop else "▶️ একবার চলবে"
        text = (
            "🔴 **লাইভ স্ট্রিমিং স্টুডিও (Facebook / YouTube)**\n\n"
            f"📁 **ফাইল:** `{draft.file_name}`\n"
            f"📦 **সাইজ:** `{format_bytes(draft.file_size)}` | ⏱️ **দৈর্ঘ্য:** `{dur_str}`\n\n"
            f"📡 **প্ল্যাটফর্ম:** `{_live_platform_label(draft.live_platform)}`\n"
            f"🔑 **Facebook Key:** {fb_status}\n"
            f"🔑 **YouTube Key:** {yt_status}\n"
            f"✍️ **ঘোরাঘুরি করা লেখা:** {text_status}\n"
            f"🖼️ **ছবি/লোগো ওভারলে:** {logo_status}\n"
            f"📺 **কোয়ালিটি:** `{_live_quality_label(draft.live_quality)}`\n"
            f"🔁 **লুপ:** `{loop_label}`"
            f"{_build_trim_status_line(draft)}\n\n"
            "ভিডিওটি সরাসরি আপনার **Facebook বা YouTube Live**-এ স্ট্রিম হবে — চাইলে দুটোতেই একসাথে চালাতে পারবেন!"
        )

        rows = [
            tool_row1,
            tool_row2,
            [
                InlineKeyboardButton(
                    f"📘 Facebook{' ✅' if draft.live_platform == 'fb' else ''}",
                    callback_data="live_plat:fb",
                ),
                InlineKeyboardButton(
                    f"▶️ YouTube{' ✅' if draft.live_platform == 'yt' else ''}",
                    callback_data="live_plat:yt",
                ),
                InlineKeyboardButton(
                    f"🔥 দুটোই{' ✅' if draft.live_platform == 'both' else ''}",
                    callback_data="live_plat:both",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🔑 FB Key {'বদলান' if keys['fb'] else 'দিন'}",
                    callback_data="live_ask_key:fb",
                ),
                InlineKeyboardButton(
                    f"🔑 YT Key {'বদলান' if keys['yt'] else 'দিন'}",
                    callback_data="live_ask_key:yt",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"✍️ লেখা: {'চালু ✅' if draft.live_use_text else 'বন্ধ ❌'}",
                    callback_data="live_toggle_text",
                ),
                InlineKeyboardButton("✏️ লেখা লিখুন", callback_data="live_ask_text"),
            ],
        ]
        if draft.live_use_text:
            rows.append([
                InlineKeyboardButton(
                    f"🔄 চতুর্পাশে{' ✅' if draft.live_text_motion == 'roam' else ''}",
                    callback_data="live_motion:roam",
                ),
                InlineKeyboardButton(
                    f"⬅️ স্ক্রলিং{' ✅' if draft.live_text_motion == 'marquee' else ''}",
                    callback_data="live_motion:marquee",
                ),
                InlineKeyboardButton(
                    f"📌 স্থির{' ✅' if draft.live_text_motion == 'static' else ''}",
                    callback_data="live_motion:static",
                ),
            ])
        rows.extend([
            [
                InlineKeyboardButton(
                    f"🖼️ লোগো: {'চালু ✅' if draft.live_use_logo else 'বন্ধ ❌'}",
                    callback_data="live_toggle_logo",
                ),
                InlineKeyboardButton("📤 লোগো পাঠান", callback_data="live_ask_logo"),
            ],
            [
                InlineKeyboardButton(
                    f"720p{' ✅' if draft.live_quality == '720p' else ''}",
                    callback_data="live_qual:720p",
                ),
                InlineKeyboardButton(
                    f"1080p{' ✅' if draft.live_quality == '1080p' else ''}",
                    callback_data="live_qual:1080p",
                ),
                InlineKeyboardButton(
                    f"Original{' ✅' if draft.live_quality == 'original' else ''}",
                    callback_data="live_qual:original",
                ),
            ],
            [
                InlineKeyboardButton(
                    f"🔁 লুপ: {'চালু ✅' if draft.live_loop else 'একবার ▶️'}",
                    callback_data="live_toggle_loop",
                ),
                InlineKeyboardButton(
                    f"⏩ শুরু: {_format_trim_short_bn(draft.trim_start_sec)}",
                    callback_data="ask_trim:start",
                ),
                InlineKeyboardButton(
                    f"⏪ শেষ: {_format_trim_short_bn(draft.trim_end_sec)}",
                    callback_data="ask_trim:end",
                ),
                InlineKeyboardButton(
                    f"🔁 সামনে: {_format_trim_short_bn(draft.move_end_sec)}",
                    callback_data="ask_trim:move_end",
                ),
            ],
            [
                InlineKeyboardButton("🔴 লাইভ শুরু করুন", callback_data="start_job"),
                InlineKeyboardButton("❌ বাতিল", callback_data="cancel_draft"),
            ],
        ])
        if keys["fb"] or keys["yt"]:
            clear_row = []
            if keys["fb"]:
                clear_row.append(InlineKeyboardButton("🗑️ FB Key মুছুন", callback_data="live_del_key:fb"))
            if keys["yt"]:
                clear_row.append(InlineKeyboardButton("🗑️ YT Key মুছুন", callback_data="live_del_key:yt"))
            rows.append(clear_row)
        return text, InlineKeyboardMarkup(rows)

    # ==========================================
    # Facebook Tool (১:১ স্কয়ার ওভারলে মোড)
    # ==========================================
    split_label = "পুরো ভিডিও (একসাথে)" if not draft.split_minutes else f"প্রতি {draft.split_minutes} মিনিট পরপর"

    has_left, has_right, _, _ = get_overlay_status(draft.user_id)
    left_status = "✅ সেট করা আছে" if has_left else "❌ দেওয়া হয়নি (আবশ্যক)"
    right_status = "✅ সেট করা আছে" if has_right else "❌ দেওয়া হয়নি (আবশ্যক)"

    bgm_path = get_user_bgm_path(draft.user_id)
    bgm_pct = int(round(draft.bgm_volume * 100))
    if draft.mix_bgm and bgm_path:
        bgm_status = f"✅ চালু (মিউজিক ভলিউম: `{bgm_pct}%` — মূল ভয়েস স্পষ্ট থাকবে)"
    elif draft.mix_bgm and not bgm_path:
        bgm_status = "❌ মিউজিক ফাইল দেওয়া হয়নি"
    elif bgm_path:
        bgm_status = "⏸️ বন্ধ (মিউজিক সেভ করা আছে)"
    else:
        bgm_status = "⏸️ বন্ধ (ঐচ্ছিক)"

    warn_note = ""
    if not (has_left and has_right):
        warn_note = "\n\n⚠️ **ওভারলে PNG ছাড়া এডিটিং শুরু হবে না!** নিচের বাটন থেকে বাম ও ডান PNG দিন।"

    if draft.canvas_size <= 540:
        res_label = "540p (টার্বো স্পিড 🚀)"
    elif draft.canvas_size <= 720:
        res_label = "720p (দ্রুত)"
    else:
        res_label = "1080p (HD)"
    text = (
        "📘 **Facebook ভিডিও এডিটিং সেটআপ**\n\n"
        f"📁 **ফাইল:** `{draft.file_name}`\n"
        f"📦 **সাইজ:** `{format_bytes(draft.file_size)}`\n"
        f"⏱️ **সময়কাল:** `{dur_str}`\n\n"
        f"⚡ **স্পিড:** `{draft.speed:.2f}x`\n"
        f"📐 **আউটপুট কোয়ালিটি:** `{res_label}`\n"
        f"✂️ **কাটার নিয়ম:** `{split_label}`\n"
        f"📝 **উপরের বাংলা টেক্সট:** `{draft.title_text}`\n"
        f"🖼️ **বাম ওভারলে (Left PNG):** {left_status}\n"
        f"🖼️ **ডান ওভারলে (Right PNG):** {right_status}\n"
        f"🎵 **ব্যাকগ্রাউন্ড মিউজিক:** {bgm_status}\n"
        f"🎙️ **ভয়েস চেঞ্জ ও কপিরাইট সেফ:** `{_voice_mode_label(draft.voice_mode, draft.vocal_focus)}`\n"
        f"🔍 **জুম-ইন / জুম-আউট:** `{_zoom_mode_label(draft.zoom_mode)}` | "
        f"🪞 **ভিডিও মিরর:** {'✅ চালু (ফ্লিপ)' if draft.mirror_video else '⏸️ বন্ধ'}"
        f"{_build_trim_status_line(draft)}"
        f"{warn_note}\n\n"
        "নিচের বাটন থেকে সেটিংস ঠিক করে **এডিটিং শুরু করুন** চাপুন:"
    )

    # স্পিড বাটন সারি
    speed_buttons = []
    for sp in config.SPEED_OPTIONS:
        mark = " ✅" if abs(draft.speed - sp) < 0.001 else ""
        speed_buttons.append(
            InlineKeyboardButton(f"{sp:.2f}x{mark}", callback_data=f"set_speed:{sp}")
        )

    # রেজোলিউশন / স্পিড মোড বাটন সারি
    res_row = [
        InlineKeyboardButton(
            f"🚀 540p টার্বো{' ✅' if draft.canvas_size <= 540 else ''}",
            callback_data="set_res:540",
        ),
        InlineKeyboardButton(
            f"⚡ 720p দ্রুত{' ✅' if 540 < draft.canvas_size <= 720 else ''}",
            callback_data="set_res:720",
        ),
        InlineKeyboardButton(
            f"📺 1080p HD{' ✅' if draft.canvas_size >= 1080 else ''}",
            callback_data="set_res:1080",
        ),
    ]

    # স্প্লিট বাটন সারি ১
    full_mark = " ✅" if draft.split_minutes is None else ""
    split_row1 = [
        InlineKeyboardButton(f"পুরো ভিডিও{full_mark}", callback_data="set_split:0"),
    ]
    for mins in [10, 15, 20]:
        mark = " ✅" if draft.split_minutes == mins else ""
        split_row1.append(
            InlineKeyboardButton(f"{mins} মিনিট{mark}", callback_data=f"set_split:{mins}")
        )

    # স্প্লিট বাটন সারি ২ (৫ মিনিট ও কাস্টম মিনিট)
    m5_mark = " ✅" if draft.split_minutes == 5 else ""
    custom_mark = " ✅" if (draft.split_minutes and draft.split_minutes not in [5, 10, 15, 20]) else ""
    split_row2 = [
        InlineKeyboardButton(f"5 মিনিট{m5_mark}", callback_data="set_split:5"),
        InlineKeyboardButton(f"কাস্টম মিনিট ✏️{custom_mark}", callback_data="ask_custom_split"),
    ]

    # টেক্সট, মিরর ও ওভারলে বাটন সারি
    title_row = [
        InlineKeyboardButton("📝 বাংলা টেক্সট বদলান", callback_data="ask_custom_title"),
        InlineKeyboardButton(
            f"🪞 মিরর: {'চালু ✅' if draft.mirror_video else 'বন্ধ ❌'}",
            callback_data="toggle_mirror",
        ),
    ]
    overlay_row = [
        InlineKeyboardButton(
            f"⬅️ বাম PNG {'✅' if has_left else '❗'}",
            callback_data="ask_overlay:left",
        ),
        InlineKeyboardButton(
            f"➡️ ডান PNG {'✅' if has_right else '❗'}",
            callback_data="ask_overlay:right",
        ),
    ]

    # ব্যাকগ্রাউন্ড মিউজিক মিক্সিং বাটন সারি
    if bgm_path:
        bgm_row = [
            InlineKeyboardButton(
                f"🎵 মিউজিক মিক্স: {'চালু ✅' if draft.mix_bgm else 'বন্ধ ❌'}",
                callback_data="toggle_bgm",
            ),
            InlineKeyboardButton("🎶 মিউজিক বদলান", callback_data="ask_bgm"),
        ]
    else:
        bgm_row = [
            InlineKeyboardButton("🎵 মিউজিক মিক্স যুক্ত করুন ➕", callback_data="ask_bgm"),
        ]

    rows = [
        tool_row1,
        tool_row2,
        speed_buttons,
        res_row,
        split_row1,
        split_row2,
        title_row,
        overlay_row,
        bgm_row,
    ]

    # মিউজিক মিক্স চালু থাকলে ভলিউম বাটন সারি দেখানো
    if draft.mix_bgm and bgm_path:
        vol_row = []
        for vol in config.BGM_VOLUME_OPTIONS:
            pct = int(round(vol * 100))
            mark = " ✅" if abs(draft.bgm_volume - vol) < 0.005 else ""
            vol_row.append(
                InlineKeyboardButton(f"🔊 {pct}%{mark}", callback_data=f"set_bgm_vol:{vol}")
            )
        rows.append(vol_row)

    # ভয়েস চেঞ্জ ও জুম-ইন/জুম-আউট বাটন সারি
    rows.append([
        InlineKeyboardButton(
            f"🎙️ ভয়েস চেঞ্জ: {_voice_mode_label(draft.voice_mode, draft.vocal_focus)}",
            callback_data="toggle_vocal",
        ),
    ])
    rows.append([
        InlineKeyboardButton(
            f"🔍 জুম-ইন/আউট: {_zoom_mode_label(draft.zoom_mode)}",
            callback_data="toggle_zoom",
        ),
    ])

    rows.append([
        InlineKeyboardButton(
            f"⏩ শুরু: {_format_trim_short_bn(draft.trim_start_sec)}",
            callback_data="ask_trim:start",
        ),
        InlineKeyboardButton(
            f"⏪ শেষ: {_format_trim_short_bn(draft.trim_end_sec)}",
            callback_data="ask_trim:end",
        ),
        InlineKeyboardButton(
            f"🔁 সামনে: {_format_trim_short_bn(draft.move_end_sec)}",
            callback_data="ask_trim:move_end",
        ),
    ])

    # শুরু ও বাতিল বাটন
    start_label = "✅ এডিটিং শুরু করুন" if (has_left and has_right) else "🖼️ আগে ওভারলে PNG দিন"
    action_row = [
        InlineKeyboardButton(start_label, callback_data="start_job"),
        InlineKeyboardButton("❌ বাতিল", callback_data="cancel_draft"),
    ]
    rows.append(action_row)

    pending_count = len(_get_user_pending_drafts(draft.user_id))
    if pending_count >= 2:
        rows.append([
            InlineKeyboardButton(
                f"🚀 সব শুরু করুন ({pending_count}টি)",
                callback_data="start_all_jobs",
            ),
            InlineKeyboardButton(
                "📋 সেটিংস সব কার্ডে দিন",
                callback_data="sync_draft_settings",
            ),
        ])

    keyboard = InlineKeyboardMarkup(rows)
    return text, keyboard


async def safe_edit_message(message: Message, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
    """FloodWait ও MessageNotModified এরর সামলে নিরাপদে মেসেজ এডিট করে"""
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except MessageNotModified:
        pass
    except FloodWait as fw:
        await asyncio.sleep(fw.value + 1)
        try:
            await message.edit_text(text, reply_markup=reply_markup)
        except Exception:
            pass
    except Exception:
        pass


async def _refresh_user_drafts(
    client: Client,
    user_id: int,
    exclude_key: Optional[tuple[int, int]] = None,
) -> None:
    """ইউজারের খোলা থাকা সাম্প্রতিক ড্রাফট কার্ডগুলো আপডেট করে"""
    for d in _get_user_pending_drafts(user_id)[-6:]:
        k = (d.chat_id, d.menu_msg_id)
        if exclude_key and k == exclude_key:
            continue
        txt, kb = build_setup_text_and_keyboard(d)
        try:
            await client.edit_message_text(d.chat_id, d.menu_msg_id, txt, reply_markup=kb)
        except MessageNotModified:
            pass
        except Exception:
            pass


def _build_start_home(user_id: int, first_name: str, caps: Optional[dict] = None) -> tuple[str, InlineKeyboardMarkup]:
    """/start কমান্ডের জন্য আকর্ষণীয় ও ইউনিক স্বাগতম মেসেজ এবং হোম বাটন তৈরি করে"""
    safe_name = (first_name or "বন্ধু").strip()
    has_left, has_right, _, _ = get_overlay_status(user_id)
    has_bgm = get_user_bgm_path(user_id) is not None
    ibg_path, _ = get_user_yt_ibg_paths(user_id)
    has_yt_ibg = os.path.isfile(ibg_path)
    has_yt_bgm = get_user_yt_bgm_path(user_id) is not None
    has_tk_ov = os.path.isfile(get_user_tk_overlay_path(user_id))
    default_mode = user_default_tool.get(user_id, "fb")
    tool_names = {
        "fb": "📘 Facebook Tool",
        "yt": "▶️ YouTube Copyright Tool",
        "tk": "🎵 TikTok 9:16 Tool",
        "hl": "✨ Facebook হাইলাইট টুল",
        "cut": "✂️ ভিডিও কাটিং টুল",
        "live": "🔴 লাইভ স্ট্রিম (FB/YT)",
    }
    active_tool_label = tool_names.get(default_mode, "📘 Facebook Tool")

    engine_note = ""
    if caps is not None:
        engine_note = (
            f"• ইঞ্জিন ও বাংলা ফন্ট: {'✅ প্রস্তুত' if (caps.get('ffmpeg') and caps.get('raqm')) else '⚙️ চেক করুন'}\n"
        )

    text = (
        f"✨ **স্বাগতম, {safe_name}!** ✨\n"
        "🎬 **স্মার্ট ভিডিও এডিটিং স্টুডিওতে আপনাকে স্বাগতম**\n\n"
        "এখানে কোনো ঝামেলা ছাড়াই সরাসরি **ভিডিও পাঠিয়ে** যেকোনো ধরনের প্রফেশনাল এডিটিং করতে পারবেন — "
        f"একসাথে **{config.MAX_CONCURRENT_JOBS}টি ভিডিও পর্যন্ত ডাউনলোডিং + এডিটিং + আপলোডিং সমান্তরালভাবে চলবে!** 🚀\n\n"
        "🎯 **কিভাবে শুরু করবেন?**\n"
        "১️⃣ আপনার গ্যালারি থেকে **১টি বা একসাথে একাধিক ভিডিও** সরাসরি এখানে পাঠান।\n"
        "২️⃣ ভিডিও পাঠালেই নিচে পছন্দমতো টুল (**📘 Facebook**, **▶️ YouTube**, **🎵 TikTok**, **✨ হাইলাইট**, **✂️ কাটিং টুল** ও **🔴 লাইভ স্ট্রিম**) চলে আসবে।\n"
        "৩️⃣ এক ক্লিকেই শুরু করুন — একদিকে এডিটিং আর অন্যদিকে সুপারফাস্ট আপলোড একসাথেই চলবে!\n\n"
        "📌 **আপনার বর্তমান স্ট্যাটাস:**\n"
        f"{engine_note}"
        f"• সক্রিয় মোড: `{active_tool_label}`\n"
        f"• FB ওভারলে ও BGM: `বাম {'✅' if has_left else '❌'} | ডান {'✅' if has_right else '❌'} | 🎵 {'✅' if has_bgm else '⏸️'}`\n"
        f"• YouTube IBG ও TikTok ওভারলে: `IBG {'✅' if has_yt_ibg else '❌'} | 🎵 {'✅' if has_yt_bgm else '⏸️'} | TikTok ছবি {'✅' if has_tk_ov else '⏸️'}`\n\n"
        "👇 **বিস্তারিত জানতে `ℹ️ এবাউট` চাপুন অথবা নিচের যেকোনো টুল বেছে নিন:**"
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"📘 Facebook{' ✅' if default_mode == 'fb' else ''}", callback_data="nav:fb"),
            InlineKeyboardButton(f"▶️ YouTube{' ✅' if default_mode == 'yt' else ''}", callback_data="nav:yt"),
            InlineKeyboardButton(f"🎵 TikTok{' ✅' if default_mode == 'tk' else ''}", callback_data="nav:tk"),
        ],
        [
            InlineKeyboardButton(f"✨ হাইলাইট{' ✅' if default_mode == 'hl' else ''}", callback_data="nav:hl"),
            InlineKeyboardButton(f"✂️ কাটিং টুল{' ✅' if default_mode == 'cut' else ''}", callback_data="nav:cut"),
            InlineKeyboardButton(f"🔴 লাইভ স্ট্রিম{' ✅' if default_mode == 'live' else ''}", callback_data="nav:live"),
        ],
        [
            InlineKeyboardButton("🖼️ FB ওভারলে দিন", callback_data="nav:overlay"),
            InlineKeyboardButton("🎵 মিউজিক দিন", callback_data="nav:music"),
        ],
        [
            InlineKeyboardButton("ℹ️ এবাউট — সব ফিচার দেখুন", callback_data="nav:about"),
        ],
    ])
    return text, keyboard


def _build_about_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """এবাউট অপশনে ক্লিক করলে বটের সব এডিটিং সুবিধার বিস্তারিত তালিকা দেখায়"""
    default_mode = user_default_tool.get(user_id, "fb")
    text = (
        "ℹ️ **এবাউট — এই বট দিয়ে আপনি কী কী এডিট করতে পারবেন**\n\n"
        "📘 **১. Facebook Video Editor (`1:1` স্কয়ার মোড)**\n"
        "• নিচের বাম ও ডান PNG ওভারলে, উপরের যুক্তবর্ণসহ বাংলা টেক্সট (`পার্ট ,1`..), জুম-ইন/আউট, মিরর, স্পিড ও ভয়েস/BGM মিক্স\n\n"
        "▶️ **২. YouTube Copyright Tool (ডুয়াল-ফ্রেম IBG)**\n"
        "• যেকোনো ডুয়াল-ফ্রেম IBG অটো-ডিটেক্ট, জুম-ইন/আউট, MCN অ্যান্টি-কপিরাইট অডিও + BGM, ঐচ্ছিক Country Blocker ও My Video\n\n"
        "🎵 **৩. TikTok 9:16 ভিডিও এডিটর**\n"
        "• মাঝখানে মূল ভিডিও, উপরে ঐচ্ছিক ওভারলে ছবি এবং নিচে সাদা-গোলাপি-কালো স্টাইলিশ বাংলা লেখা (`পার্ট ১`..)\n"
        "• ওভারলে **সহ বা ছাড়া**, লেখা **সহ বা ছাড়া** এবং ১/২/৩/৫/১০/কাস্টম মিনিটে পার্ট-বাই-পার্ট কাটা\n\n"
        "✨ **৪. Facebook স্মার্ট হাইলাইট টুল**\n"
        "• পুরো ভিডিও বিশ্লেষণ করে সেরা ও ইন্টারেস্টিং অংশগুলো থেকে **৩, ৪, ৫ বা ১০ মিনিটের** হাইলাইট ভিডিও তৈরি (`FB 1:1` বা অরিজিনাল ফ্রেমে)\n\n"
        "✂️ **৫. স্মার্ট ভিডিও কাটিং ও ট্রিম টুল**\n"
        "• ভিডিওর **শুরু থেকে ৫/১০ সেকেন্ড বা যেকোনো সময়** এবং **শেষ থেকে ১মি ১০সে. বা ইচ্ছামতো অংশ** কেটে বাকিটা সরাসরি আপলোড, অথবা পার্ট-বাই-পার্ট ভাগ\n\n"
        "🔴 **৬. লাইভ স্ট্রিমিং স্টুডিও (Facebook & YouTube Live)**\n"
        "• Stream Key দিয়ে সরাসরি **Facebook Live**, **YouTube Live** অথবা দুটোতেই একসাথে লাইভ স্ট্রিম, সাথে ভিডিওর চতুর্পাশে ঘোরাঘুরি করা বাংলা/ইংরেজি লেখা ও কাস্টম লোগো ওভারলে!\n\n"
        "🎬 **শুরু করতে এখনই আপনার ভিডিও পাঠান বা নিচের যেকোনো মোড বেছে নিন:**"
    )
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"📘 Facebook{' ✅' if default_mode == 'fb' else ''}", callback_data="nav:fb"),
            InlineKeyboardButton(f"▶️ YouTube{' ✅' if default_mode == 'yt' else ''}", callback_data="nav:yt"),
            InlineKeyboardButton(f"🎵 TikTok{' ✅' if default_mode == 'tk' else ''}", callback_data="nav:tk"),
        ],
        [
            InlineKeyboardButton(f"✨ হাইলাইট{' ✅' if default_mode == 'hl' else ''}", callback_data="nav:hl"),
            InlineKeyboardButton(f"✂️ কাটিং টুল{' ✅' if default_mode == 'cut' else ''}", callback_data="nav:cut"),
            InlineKeyboardButton(f"🔴 লাইভ স্ট্রিম{' ✅' if default_mode == 'live' else ''}", callback_data="nav:live"),
        ],
        [
            InlineKeyboardButton("⬅️ স্বাগতম মেনুতে ফিরে যান", callback_data="nav:home"),
        ],
    ])
    return text, keyboard


@app.on_message(filters.command("start"))
async def cmd_start(client: Client, message: Message) -> None:
    logger.info("📩 /start কমান্ড পাওয়া গেছে (User ID: %s)", message.from_user.id if message.from_user else "unknown")
    if not is_authorized(message.from_user.id if message.from_user else None):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return

    caps = await check_system_capabilities()
    user_id = message.from_user.id if message.from_user else 0
    first_name = (message.from_user.first_name or "বন্ধু") if message.from_user else "বন্ধু"
    text, keyboard = _build_start_home(user_id, first_name, caps=caps)
    await message.reply_text(text, reply_markup=keyboard)


@app.on_message(filters.command(["youtube", "yt"]))
async def cmd_youtube(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    user_default_tool[user_id] = "yt"
    draft = _get_active_draft(user_id)
    if draft:
        draft.tool_mode = "yt"
        await _refresh_user_drafts(client, user_id)
    ibg_path, _ = get_user_yt_ibg_paths(user_id)
    if not os.path.isfile(ibg_path):
        awaiting_yt_media[user_id] = "ibg"
        await message.reply_text(
            "▶️ **YouTube Copyright Tool চালু হয়েছে!**\n\n"
            "🎞️ **এখন আপনার ডুয়াল-ফ্রেম IBG ভিডিওটি পাঠান:**\n"
            "*(কাস্টমাইজ করা যেকোনো ডুয়াল-ফ্রেম IBG হতে পারে — বট অটোমেটিক ফ্রেম শনাক্ত করবে)*"
        )
    else:
        await message.reply_text(
            "▶️ **YouTube Copyright Tool মোড সক্রিয়!**\n"
            "এখন এডিট করার জন্য মূল ভিডিও পাঠান (একসাথে ৩-৪টি ভিডিও পাঠাতে পারেন)।"
        )


@app.on_message(filters.command(["facebook", "fb"]))
async def cmd_facebook(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    user_default_tool[user_id] = "fb"
    awaiting_yt_media.pop(user_id, None)
    awaiting_tk_overlay.pop(user_id, None)
    await message.reply_text("📘 **Facebook Tool মোড সক্রিয় হয়েছে!** এখন আপনার ভিডিও পাঠান (একসাথে ৩-৪টি ভিডিও পাঠাতে পারেন)।")


@app.on_message(filters.command(["tiktok", "tk"]))
async def cmd_tiktok(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    user_default_tool[user_id] = "tk"
    awaiting_yt_media.pop(user_id, None)
    draft = _get_active_draft(user_id)
    if draft:
        draft.tool_mode = "tk"
        await _refresh_user_drafts(client, user_id)
    await message.reply_text(
        "🎵 **TikTok 9:16 এডিটিং মোড সক্রিয় হয়েছে!**\n"
        "এখন এডিট করার জন্য ভিডিও পাঠান (উপরে ওভারলে ও নিচে লেখা সহ বা ছাড়া যেকোনোভাবেই পার্ট-বাই-পার্ট করতে পারবেন)।"
    )


@app.on_message(filters.command(["highlight", "hl"]))
async def cmd_highlight(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    user_default_tool[user_id] = "hl"
    awaiting_yt_media.pop(user_id, None)
    draft = _get_active_draft(user_id)
    if draft:
        draft.tool_mode = "hl"
        await _refresh_user_drafts(client, user_id)
    await message.reply_text(
        "✨ **Facebook স্মার্ট হাইলাইট মোড সক্রিয় হয়েছে!**\n"
        "এখন লম্বা ভিডিও পাঠান — বট ইন্টারেস্টিং অংশগুলো বেছে ৩/৪/৫/১০ মিনিটের হাইলাইট বানিয়ে দেবে।"
    )


@app.on_message(filters.command(["cut", "split", "trim"]))
async def cmd_cut(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    user_default_tool[user_id] = "cut"
    awaiting_yt_media.pop(user_id, None)
    draft = _get_active_draft(user_id)
    if draft:
        draft.tool_mode = "cut"
        await _refresh_user_drafts(client, user_id)
    await message.reply_text(
        "✂️ **ভিডিও কাটিং ও ট্রিম টুল মোড সক্রিয় হয়েছে!**\n"
        "এখন যেকোনো ভিডিও পাঠান — শুরু/শেষ থেকে ইচ্ছামতো অংশ কেটে ফেলা বা পার্ট-বাই-পার্ট ভাগ করতে পারবেন।"
    )


@app.on_message(filters.command(["live", "stream"]))
async def cmd_live(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    user_default_tool[user_id] = "live"
    awaiting_yt_media.pop(user_id, None)
    awaiting_tk_overlay.pop(user_id, None)
    draft = _get_active_draft(user_id)
    if draft:
        draft.tool_mode = "live"
        await _refresh_user_drafts(client, user_id)
    await message.reply_text(
        "🔴 **লাইভ স্ট্রিমিং মোড সক্রিয় হয়েছে!**\n"
        "এখন আপনার ভিডিও পাঠান — তারপর Stream Key দিয়ে সরাসরি **Facebook Live** বা **YouTube Live** (বা দুটোতেই একসাথে) লাইভ করতে পারবেন, সাথে ঘোরাঘুরি করা বাংলা/ইংরেজি লেখা ও লোগো ওভারলে!"
    )


@app.on_message(filters.command("overlay"))
async def cmd_overlay(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return

    awaiting_bgm.pop(user_id, None)
    awaiting_yt_media.pop(user_id, None)
    awaiting_overlay[user_id] = "both_left"
    await message.reply_text(
        "🖼️ **ওভারলে PNG সেটআপ (১/২)**\n\n"
        "প্রথমে নিচের **বাম পাশের (Left)** PNG ছবিটি পাঠান।\n"
        "*(টিপস: ছবির পেছনের অংশ স্বচ্ছ/Transparent রাখতে **File / Document** হিসেবে পাঠান)*"
    )


@app.on_message(filters.command("music"))
async def cmd_music(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return

    awaiting_overlay.pop(user_id, None)
    draft = _get_active_draft(user_id)
    if (draft and draft.tool_mode == "yt") or (not draft and user_default_tool.get(user_id) == "yt"):
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media[user_id] = "yt_bgm"
    else:
        awaiting_yt_media.pop(user_id, None)
        awaiting_bgm[user_id] = True
    await message.reply_text(
        "🎵 **কপিরাইট-ফ্রি ব্যাকগ্রাউন্ড মিউজিক সেটআপ**\n\n"
        "এখন আপনার **মিউজিক / অডিও ফাইল** (MP3 / M4A / WAV / Voice) পাঠান।\n"
        "*(ভিডিও এডিটের সময় এটি মূল ভিডিওর সাউন্ডের সাথে বারবার রিপিট হয়ে মিক্স হবে)*"
    )


@app.on_message(filters.command(["help", "about"]) & filters.private)
async def cmd_help(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return
    text, keyboard = _build_about_view(user_id)
    await message.reply_text(text, reply_markup=keyboard)


@app.on_message(filters.command("cancel") & filters.private)
async def cmd_cancel(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    for d in _get_user_pending_drafts(user_id):
        drafts_by_msg.pop((d.chat_id, d.menu_msg_id), None)
    user_active_draft_key.pop(user_id, None)
    awaiting_overlay.pop(user_id, None)
    awaiting_tk_overlay.pop(user_id, None)
    awaiting_bgm.pop(user_id, None)
    awaiting_yt_media.pop(user_id, None)

    user_jobs = _get_user_active_jobs(user_id)
    if user_jobs:
        for _, info in user_jobs:
            info["cancel_event"].set()
        await message.reply_text(f"🛑 আপনার চলমান {len(user_jobs)}টি ভিডিও এডিটিং কাজ বাতিল করার অনুরোধ পাঠানো হয়েছে।")
    else:
        await message.reply_text("ℹ️ বর্তমানে আপনার কোনো চলমান কাজ বা অপেক্ষমাণ ধাপ নেই।")


async def _handle_bgm_upload(
    client: Client,
    message: Message,
    user_id: int,
    orig_name: str,
    for_yt: bool = False,
) -> None:
    """ইউজারের পাঠানো কপিরাইট-ফ্রি ব্যাকগ্রাউন্ড মিউজিক সেভ করে (Facebook বা YouTube Tool-এর জন্য)"""
    ext = os.path.splitext(orig_name.lower())[1]
    if ext not in ALLOWED_AUDIO_EXTS:
        ext = ".mp3"

    temp_path = os.path.join(config.DOWNLOAD_DIR, f"bgm_{user_id}_{uuid.uuid4().hex[:6]}{ext}")
    norm_temp = os.path.join(config.DOWNLOAD_DIR, f"bgm_norm_{user_id}_{uuid.uuid4().hex[:6]}.m4a")
    target_path = (
        os.path.join(config.ASSETS_DIR, f"u_{user_id}_yt_bgm.m4a")
        if for_yt
        else os.path.join(config.ASSETS_DIR, f"u_{user_id}_bgm.m4a")
    )

    wait_msg = await message.reply_text("⏳ ব্যাকগ্রাউন্ড মিউজিক যাচাই ও ভলিউম লেভেল ঠিক করা হচ্ছে...")
    try:
        downloaded = await client.download_media(message, file_name=temp_path)
        if not downloaded or not os.path.isfile(downloaded):
            raise RuntimeError("মিউজিক ফাইলটি ডাউনলোড করা যায়নি।")

        dur_sec = await normalize_bgm_audio(downloaded, norm_temp)

        if not for_yt:
            prefix = f"u_{user_id}_bgm"
            for old_name in os.listdir(config.ASSETS_DIR):
                if old_name.startswith(prefix):
                    try:
                        os.remove(os.path.join(config.ASSETS_DIR, old_name))
                    except OSError:
                        pass

        os.replace(norm_temp, target_path)
        if for_yt:
            awaiting_yt_media.pop(user_id, None)
        else:
            awaiting_bgm.pop(user_id, None)

        dur_label = format_duration(dur_sec) if dur_sec > 0 else "প্রস্তুত"
        await safe_edit_message(
            wait_msg,
            f"✅ **{'YouTube ' if for_yt else ''}ব্যাকগ্রাউন্ড মিউজিক সেভ হয়েছে!** (`{dur_label}`)\n"
            "এখন ভিডিও এডিটের সময় এটি মূল সাউন্ডের সাথে পুরো ভিডিওজুড়ে বারবার রিপিট হয়ে মিক্স হবে।"
        )

        # খোলা থাকা সব ড্রাফট কার্ড আপডেট করা ও ব্যাকগ্রাউন্ড মিউজিক চালু করা
        for d in _get_user_pending_drafts(user_id):
            if for_yt:
                d.yt_mix_bgm = True
            else:
                d.mix_bgm = True
                d.vocal_focus = True
                d.tk_mix_bgm = True
                d.tk_vocal_focus = True
                d.hl_mix_bgm = True
                d.hl_vocal_focus = True
        await _refresh_user_drafts(client, user_id)

    except Exception as exc:
        await safe_edit_message(wait_msg, f"❌ মিউজিক সেভ করতে সমস্যা হয়েছে: `{exc}`")
    finally:
        for tmp_f in (temp_path, norm_temp):
            if os.path.isfile(tmp_f):
                try:
                    os.remove(tmp_f)
                except OSError:
                    pass


async def _handle_yt_video_asset(
    client: Client,
    message: Message,
    user_id: int,
    asset_kind: str,
    orig_name: str,
    file_size: int,
) -> None:
    """YouTube Copyright Tool এর জন্য IBG, Country Blocker Video অথবা My Video সেভ করে"""
    safe_ext = os.path.splitext(orig_name.lower())[1] or ".mp4"
    temp_dl = os.path.join(config.DOWNLOAD_DIR, f"yt_asset_{asset_kind}_{user_id}_{uuid.uuid4().hex[:6]}{safe_ext}")

    kind_labels = {
        "ibg": "IBG ভিডিও",
        "cb": "Country Blocker Video",
        "myvid": "My Video",
    }
    label = kind_labels.get(asset_kind, "ভিডিও")
    wait_msg = await message.reply_text(f"⬇️ **{label} ডাউনলোড হচ্ছে...**")

    loop = asyncio.get_running_loop()
    dl_start = time.monotonic()
    dl_last = [0.0]

    def on_dl_progress(current: int, total: int) -> None:
        now = time.monotonic()
        if current < total and (now - dl_last[0]) < config.PROGRESS_UPDATE_INTERVAL:
            return
        dl_last[0] = now
        elapsed = max(0.1, now - dl_start)
        spd = current / elapsed
        pct = (current / total * 100.0) if total > 0 else 0.0
        eta = ((total - current) / spd) if (total > 0 and spd > 0) else -1.0
        txt = (
            f"⬇️ **{label} ডাউনলোড হচ্ছে...**\n"
            f"`[{make_progress_bar(pct)}]` **{pct:.1f}%**\n"
            f"📦 `{format_bytes(current)} / {format_bytes(total)}` | ⚡ `{format_bytes(spd)}/s` | ⏳ `{format_duration(eta)}`"
        )
        asyncio.run_coroutine_threadsafe(safe_edit_message(wait_msg, txt), loop)

    try:
        downloaded = await fast_download_video(
            client,
            message,
            dest_path=temp_dl,
            progress=on_dl_progress,
        )
        if not downloaded or not os.path.isfile(downloaded):
            raise RuntimeError(f"{label} ডাউনলোড করা যায়নি।")

        await safe_edit_message(wait_msg, f"🔍 **{label} পরীক্ষা করা হচ্ছে...**")

        if asset_kind == "ibg":
            layout = await detect_ibg_layout(downloaded)
            ibg_dest, ibg_json = get_user_yt_ibg_paths(user_id)
            ibg_prefix = os.path.basename(ibg_dest) + ".cache_"
            for old_cache in os.listdir(config.ASSETS_DIR):
                if old_cache.startswith(ibg_prefix):
                    try:
                        os.remove(os.path.join(config.ASSETS_DIR, old_cache))
                    except OSError:
                        pass
            os.replace(downloaded, ibg_dest)
            save_ibg_layout(layout, ibg_json)
            awaiting_yt_media.pop(user_id, None)

            extra_prompt = ""
            if get_user_yt_bgm_path(user_id) is None:
                awaiting_yt_media[user_id] = "yt_bgm"
                extra_prompt = (
                    "\n\n🎵 **এবার ব্যাকগ্রাউন্ড মিউজিক (MP3 / Audio / Voice) পাঠান:**\n"
                    "এটি মূল ভিডিওর আসল সাউন্ডের সাথে মিক্স হয়ে পুরো ভিডিওজুড়ে বারবার রিপিট হবে।\n"
                    "*(মিউজিক ছাড়াই এডিট করতে চাইলে সরাসরি সেটআপ কার্ড থেকে **এডিটিং শুরু করুন** চাপুন)*"
                )

            await safe_edit_message(
                wait_msg,
                f"✅ **IBG ভিডিও সেভ ও ফ্রেম শনাক্ত হয়েছে!**\n"
                f"📐 সাইজ: `{layout.width}x{layout.height}` | বাম ফ্রেম: `{layout.x_split - layout.x_left}x{layout.y_bottom - layout.y_top}` | "
                f"ডান ফ্রেম: `{layout.x_right - layout.x_split}x{layout.y_bottom - layout.y_top}`"
                f"{extra_prompt}"
            )
        else:
            v_info = await probe_video(downloaded)
            dest = get_user_yt_cb_path(user_id) if asset_kind == "cb" else get_user_yt_myvid_path(user_id)
            os.replace(downloaded, dest)
            awaiting_yt_media.pop(user_id, None)
            await safe_edit_message(
                wait_msg,
                f"✅ **{label} সেভ হয়েছে!** (`{v_info.width}x{v_info.height}`, `{format_duration(v_info.duration)}`)\n"
                "উপরের সেটআপ মেনু থেকে অবস্থান (`মাঝখানে` / `শেষের ২মি আগে` / `একদম লাস্টে`) বেছে নিতে পারেন।"
            )

        await _refresh_user_drafts(client, user_id)

    except Exception as exc:
        await safe_edit_message(wait_msg, f"❌ {label} সেভ করতে সমস্যা হয়েছে: `{exc}`")
    finally:
        if os.path.isfile(temp_dl):
            try:
                os.remove(temp_dl)
            except OSError:
                pass


async def _handle_overlay_upload(client: Client, message: Message, user_id: int, mode: str) -> None:
    """ইউজারের পাঠানো বাম বা ডান PNG ওভারলে সেভ করে"""
    side = "left" if mode in {"left", "both_left"} else "right"
    target_path = os.path.join(config.ASSETS_DIR, f"u_{user_id}_{side}.png")
    temp_path = os.path.join(config.DOWNLOAD_DIR, f"ov_{user_id}_{uuid.uuid4().hex[:6]}")

    wait_msg = await message.reply_text("⏳ ওভারলে ছবিটি সেভ করা হচ্ছে...")
    try:
        downloaded = await client.download_media(message, file_name=temp_path)
        if not downloaded or not os.path.isfile(downloaded):
            raise RuntimeError("ছবিটি ডাউনলোড করা যায়নি।")

        # যেকোনো ইমেজ ফরম্যাটকে নিরাপদ RGBA PNG-তে সংরক্ষণ করা
        with Image.open(downloaded) as im:
            im.convert("RGBA").save(target_path, "PNG")

        if mode == "both_left":
            awaiting_overlay[user_id] = "right"
            await safe_edit_message(
                wait_msg,
                "✅ **বাম পাশের ওভারলে (Left PNG) সেভ হয়েছে!**\n\n"
                "🖼️ **ওভারলে সেটআপ (২/২):**\n"
                "এবার নিচের **ডান পাশের (Right)** PNG ছবিটি পাঠান।\n"
                "*(টিপস: স্বচ্ছ ব্যাকগ্রাউন্ডের জন্য File/Document হিসেবে পাঠান)*"
            )
            return

        awaiting_overlay.pop(user_id, None)
        side_bn = "বাম পাশের (Left)" if side == "left" else "ডান পাশের (Right)"
        await safe_edit_message(wait_msg, f"✅ **{side_bn} ওভারলে সেভ হয়েছে!**")

        await _refresh_user_drafts(client, user_id)

    except Exception as exc:
        await safe_edit_message(wait_msg, f"❌ ওভারলে সেভ করতে সমস্যা হয়েছে: `{exc}`")
    finally:
        if os.path.isfile(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


async def _handle_tk_overlay_upload(client: Client, message: Message, user_id: int) -> None:
    """TikTok টুলের উপরের ওভারলে ছবি সেভ করে"""
    target_path = get_user_tk_overlay_path(user_id)
    temp_path = os.path.join(config.DOWNLOAD_DIR, f"tkov_{user_id}_{uuid.uuid4().hex[:6]}")
    wait_msg = await message.reply_text("⏳ TikTok উপরের ওভারলে ছবিটি সেভ করা হচ্ছে...")
    try:
        downloaded = await client.download_media(message, file_name=temp_path)
        if not downloaded or not os.path.isfile(downloaded):
            raise RuntimeError("ছবিটি ডাউনলোড করা যায়নি।")

        with Image.open(downloaded) as im:
            im.convert("RGBA").save(target_path, "PNG")

        awaiting_tk_overlay.pop(user_id, None)
        for d in _get_user_pending_drafts(user_id):
            d.tk_use_overlay = True
        await safe_edit_message(wait_msg, "✅ **TikTok উপরের ওভারলে ছবি সেভ হয়েছে!**")
        await _refresh_user_drafts(client, user_id)
    except Exception as exc:
        await safe_edit_message(wait_msg, f"❌ ওভারলে ছবি সেভ করতে সমস্যা হয়েছে: `{exc}`")
    finally:
        if os.path.isfile(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@app.on_message((filters.photo | filters.video | filters.document | filters.audio | filters.voice) & filters.private)
async def handle_media_message(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not is_authorized(user_id):
        await message.reply_text("⛔ দুঃখিত, এই বটটি ব্যবহারের অনুমতি আপনার নেই।")
        return

    # ০. যদি ইউজার ব্যাকগ্রাউন্ড মিউজিক (Facebook/TikTok/Highlight বা YouTube) আপলোডের ধাপে থাকেন
    pending_yt = awaiting_yt_media.get(user_id)
    pending_bgm = awaiting_bgm.get(user_id, False)
    is_aud, aud_name = extract_audio_meta(message)
    if pending_yt == "yt_bgm" and is_aud:
        await _handle_bgm_upload(client, message, user_id, aud_name, for_yt=True)
        return
    if pending_bgm and is_aud:
        await _handle_bgm_upload(client, message, user_id, aud_name, for_yt=False)
        return

    if is_aud and not pending_bgm and pending_yt != "yt_bgm":
        await message.reply_text(
            "🎵 আপনি একটি অডিও পাঠিয়েছেন। ব্যাকগ্রাউন্ড মিউজিক হিসেবে যুক্ত করতে চাইলে `/music` কমান্ড দিন, "
            "অথবা ভিডিও পাঠানোর পর সেটআপ মেনু থেকে মিউজিক যুক্ত করার বাটন চাপুন।"
        )
        return

    # ১. যদি ইউজার ওভারলে ছবি আপলোডের ধাপে থাকেন (TikTok, Facebook বা Live Logo)
    pending_live_logo = awaiting_live_logo.get(user_id, False)
    pending_tk_ov = awaiting_tk_overlay.get(user_id, False)
    pending_ov = awaiting_overlay.get(user_id)
    is_img, _ = extract_image_meta(message)
    if pending_live_logo and is_img:
        target_path = get_live_logo_path(user_id)
        temp_path = os.path.join(config.DOWNLOAD_DIR, f"livelogo_{user_id}_{uuid.uuid4().hex[:6]}")
        wait_msg = await message.reply_text("⏳ লাইভ স্ট্রিম লোগো ছবিটি সেভ করা হচ্ছে...")
        try:
            downloaded = await client.download_media(message, file_name=temp_path)
            if not downloaded or not os.path.isfile(downloaded):
                raise RuntimeError("ছবিটি ডাউনলোড করা যায়নি।")
            normalize_logo_image(downloaded, target_path, max_size=420)
            awaiting_live_logo.pop(user_id, None)
            for d in _get_user_pending_drafts(user_id):
                d.live_use_logo = True
            await safe_edit_message(wait_msg, "✅ **লাইভ স্ট্রিম লোগো সেভ হয়েছে!** ভিডিওর উপরে ডান কোণায় দেখাবে।")
            await _refresh_user_drafts(client, user_id)
        except Exception as exc:
            await safe_edit_message(wait_msg, f"❌ লোগো সেভ করতে সমস্যা হয়েছে: `{exc}`")
        finally:
            if os.path.isfile(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
        return
    if pending_tk_ov and is_img:
        await _handle_tk_overlay_upload(client, message, user_id)
        return
    if pending_ov and is_img:
        await _handle_overlay_upload(client, message, user_id, pending_ov)
        return

    if is_img and not pending_ov and not pending_tk_ov and not pending_live_logo:
        await message.reply_text(
            "🖼️ আপনি একটি ছবি পাঠিয়েছেন। Facebook বাম/ডান ওভারলে হিসেবে দিতে চাইলে `/overlay` কমান্ড দিন, "
            "অথবা TikTok/লাইভ সেটআপ কার্ড থেকে **📤 ওভারলে / লোগো পাঠান** চাপুন।"
        )
        return

    # ২. ভিডিও ফাইল চেক করা
    is_vid, file_name, file_size, tg_duration = extract_video_meta(message)
    if not is_vid:
        await message.reply_text("⚠️ অনুগ্রহ করে একটি বৈধ ভিডিও ফাইল (MP4/MKV/MOV) পাঠান।")
        return

    # ২.৫ যদি YouTube Copyright Tool এর IBG / Country Blocker / My Video আশা করা হয়
    if pending_yt in {"ibg", "cb", "myvid"}:
        await _handle_yt_video_asset(client, message, user_id, pending_yt, file_name, file_size)
        return

    # ৩. নতুন মূল ভিডিও ড্রাফট তৈরি
    initial_title = (message.caption or "").strip() or config.DEFAULT_TITLE
    default_mode = user_default_tool.get(user_id, "fb")
    has_fb_bgm = get_user_bgm_path(user_id) is not None
    has_yt_bgm = get_user_yt_bgm_path(user_id) is not None

    draft = JobDraft(
        user_id=user_id,
        chat_id=message.chat.id,
        video_msg_id=message.id,
        menu_msg_id=0,
        file_name=file_name,
        file_size=file_size,
        tg_duration=tg_duration,
        tool_mode=default_mode,
        mix_bgm=has_fb_bgm,
        yt_mix_bgm=has_yt_bgm,
        tk_mix_bgm=has_fb_bgm,
        hl_mix_bgm=has_fb_bgm,
        title_text=initial_title,
        tk_title_text=initial_title,
        hl_title_text=initial_title,
    )

    # পেন্ডিং কাউন্ট সঠিকভাবে দেখাতে টেম্পোরারি কী ছাড়াই প্রথমে পাঠিয়ে তারপর ম্যাপে সংরক্ষণ
    text, keyboard = build_setup_text_and_keyboard(draft)
    menu_msg = await message.reply_text(text, reply_markup=keyboard, quote=True)
    draft.menu_msg_id = menu_msg.id
    key = (message.chat.id, menu_msg.id)
    drafts_by_msg[key] = draft
    user_active_draft_key[user_id] = key

    # একাধিক ভিডিও পাঠালে "🚀 সব শুরু করুন (Nটি)" বাটন সব কার্ডে দেখানো
    pending_list = _get_user_pending_drafts(user_id)
    if len(pending_list) >= 2:
        new_txt, new_kb = build_setup_text_and_keyboard(draft)
        await safe_edit_message(menu_msg, new_txt, reply_markup=new_kb)
        if len(pending_list) <= 6:
            await _refresh_user_drafts(client, user_id, exclude_key=key)


@app.on_message(filters.text & filters.private & ~filters.command(["start", "help", "about", "cancel", "overlay", "music", "youtube", "yt", "facebook", "fb", "tiktok", "tk", "highlight", "hl", "cut", "split", "trim", "live", "stream"]))
async def handle_text_input(client: Client, message: Message) -> None:
    """কাস্টম মিনিট, শুরু/শেষ ট্রিম সময় বা কাস্টম বাংলা টেক্সট ইনপুট নেওয়ার জন্য হ্যান্ডলার"""
    user_id = message.from_user.id if message.from_user else 0
    draft = _get_active_draft(user_id)
    if not draft or not draft.awaiting_input:
        return

    user_input = (message.text or "").strip()
    trans = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

    if draft.awaiting_input == "trim_combo":
        parsed_combo = _parse_combo_trim(user_input)
        if parsed_combo is None:
            await message.reply_text(
                "⚠️ সঠিক ৩টি সময় একসাথে দিন (কমা বা স্পেস দিয়ে)।\n"
                "ফরম্যাট: `শুরু_কাটা, শেষ_কাটা, শেষ_থেকে_সামনে`\n"
                "উদাহরণ: `10, 1:00, 1:30` অথবা `0 1m 45s` অথবা সব বন্ধ করতে `0, 0, 0`"
            )
            return
        new_st, new_en, new_mv = parsed_combo
        if draft.tg_duration > 0:
            kept_est = draft.tg_duration - new_st - new_en
            if kept_est < 1.0:
                await message.reply_text(
                    f"⚠️ ভিডিওর মোট দৈর্ঘ্য `{format_duration(draft.tg_duration)}` — "
                    "শুরু ও শেষ থেকে এত বেশি বাদ দিলে ভিডিওতে আর কিছু বাকি থাকবে না!"
                )
                return
            if new_mv > 0.05 and new_mv >= kept_est - 0.5:
                await message.reply_text(
                    f"⚠️ শুরু ও শেষ বাদ দেওয়ার পর ভিডিও বাকি থাকে `{format_duration(kept_est)}` — "
                    "শেষ থেকে সামনে আনার সময় অবশ্যই তার চেয়ে কম হতে হবে!"
                )
                return
        draft.trim_start_sec = new_st
        draft.trim_end_sec = new_en
        draft.move_end_sec = new_mv
        _sync_auto_cut_mode(draft)
        draft.awaiting_input = None

    elif draft.awaiting_input in {"trim_start_sec", "trim_end_sec", "trim_move_end_sec"}:
        parsed_sec = _parse_trim_seconds(user_input)
        if parsed_sec is None:
            await message.reply_text(
                "⚠️ সঠিক সময় ফরম্যাট দিন।\n"
                "উদাহরণ: `5` (৫ সেকেন্ড), `10`, `1:10` (১ মিনিট ১০ সেকেন্ড), `1m 10s`, `১ মিনিট ১০ সেকেন্ড` অথবা বন্ধ করতে `0`।"
            )
            return

        new_st = parsed_sec if draft.awaiting_input == "trim_start_sec" else draft.trim_start_sec
        new_en = parsed_sec if draft.awaiting_input == "trim_end_sec" else draft.trim_end_sec
        new_mv = parsed_sec if draft.awaiting_input == "trim_move_end_sec" else draft.move_end_sec
        if draft.tg_duration > 0:
            kept_est = draft.tg_duration - new_st - new_en
            if kept_est < 1.0:
                await message.reply_text(
                    f"⚠️ ভিডিওর মোট দৈর্ঘ্য `{format_duration(draft.tg_duration)}` — "
                    "শুরু ও শেষ থেকে এত বেশি বাদ দিলে ভিডিওতে আর কিছু বাকি থাকবে না! অনুগ্রহ করে কম সময় দিন।"
                )
                return
            if new_mv > 0.05 and new_mv >= kept_est - 0.5:
                await message.reply_text(
                    f"⚠️ শুরু ও শেষ বাদ দেওয়ার পর বাকি ভিডিওর দৈর্ঘ্য `{format_duration(kept_est)}` — "
                    "শেষ থেকে সামনে আনার সময় তার চেয়ে কম দিন!"
                )
                return

        draft.trim_start_sec = new_st
        draft.trim_end_sec = new_en
        draft.move_end_sec = new_mv
        _sync_auto_cut_mode(draft)
        draft.awaiting_input = None

    elif draft.awaiting_input in {"custom_split", "tk_custom_split", "cut_custom_split"}:
        normalized = user_input.translate(trans)
        try:
            mins = int(float(normalized))
            if mins <= 0 or mins > 300:
                raise ValueError
        except ValueError:
            await message.reply_text("⚠️ অনুগ্রহ করে ১ থেকে ৩০০ এর মধ্যে একটি সঠিক মিনিট সংখ্যা লিখুন (যেমন: `2` বা `১২`)।")
            return

        if draft.awaiting_input == "tk_custom_split":
            draft.tk_split_minutes = mins
        elif draft.awaiting_input == "cut_custom_split":
            draft.cut_minutes = mins
        else:
            draft.split_minutes = mins
        draft.awaiting_input = None

    elif draft.awaiting_input in {"live_fb_key", "live_yt_key"}:
        platform = "fb" if draft.awaiting_input == "live_fb_key" else "yt"
        plat_name = "Facebook" if platform == "fb" else "YouTube"
        try:
            saved = save_live_key(user_id, platform, user_input)
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        # নিরাপত্তার জন্য ইউজারের Stream Key মেসেজটি ডিলিট করার চেষ্টা
        try:
            await message.delete()
        except Exception:
            pass
        draft.awaiting_input = None
        await message.reply_text(
            f"🔐 **{plat_name} Stream Key নিরাপদে সেভ হয়েছে:** `{mask_stream_key(saved)}`\n"
            "*(নিরাপত্তার জন্য আপনার পাঠানো key মেসেজটি মুছে ফেলার চেষ্টা করা হয়েছে।)*"
        )

    elif draft.awaiting_input == "live_text":
        if not user_input:
            await message.reply_text("⚠️ ওভারলে লেখা খালি রাখা যাবে না। অনুগ্রহ করে বাংলা বা ইংরেজি লেখা দিন।")
            return
        draft.live_text = user_input
        draft.live_use_text = True
        draft.awaiting_input = None

    elif draft.awaiting_input in {"custom_title", "tk_custom_title", "hl_custom_title"}:
        if not user_input:
            await message.reply_text("⚠️ টেক্সট খালি রাখা যাবে না। অনুগ্রহ করে বাংলা টাইটেল লিখুন।")
            return
        if draft.awaiting_input == "tk_custom_title":
            draft.tk_title_text = user_input
            draft.tk_use_text = True
        elif draft.awaiting_input == "hl_custom_title":
            draft.hl_title_text = user_input
            draft.hl_use_text = True
        else:
            draft.title_text = user_input
        draft.awaiting_input = None

    # মেইন সেটআপ মেনু আপডেট করে দেখানো
    text, keyboard = build_setup_text_and_keyboard(draft)
    try:
        menu_msg = await client.get_messages(draft.chat_id, draft.menu_msg_id)
        await safe_edit_message(menu_msg, text, reply_markup=keyboard)
        await message.reply_text("✅ সেটিংস আপডেট হয়েছে! উপরের মেসেজ থেকে **এডিটিং শুরু করুন** চাপুন।")
    except Exception:
        new_msg = await message.reply_text(text, reply_markup=keyboard)
        old_key = (draft.chat_id, draft.menu_msg_id)
        drafts_by_msg.pop(old_key, None)
        draft.menu_msg_id = new_msg.id
        new_key = (draft.chat_id, new_msg.id)
        drafts_by_msg[new_key] = draft
        user_active_draft_key[user_id] = new_key


@app.on_callback_query()
async def handle_callbacks(client: Client, callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else 0
    data = callback.data or ""

    # /start ও About মেনুর নেভিগেশন বাটনসমূহ (ড্রাফট ছাড়াই কাজ করবে)
    if data.startswith("nav:"):
        if not is_authorized(user_id):
            await callback.answer("⛔ এই বটটি ব্যবহারের অনুমতি আপনার নেই।", show_alert=True)
            return
        action = data.split(":", 1)[1]
        first_name = (callback.from_user.first_name or "বন্ধু") if callback.from_user else "বন্ধু"

        if action == "about":
            txt, kb = _build_about_view(user_id)
            await safe_edit_message(callback.message, txt, reply_markup=kb)
            await callback.answer("সব এডিটিং ফিচার দেখানো হচ্ছে")
            return

        if action == "home":
            txt, kb = _build_start_home(user_id, first_name)
            await safe_edit_message(callback.message, txt, reply_markup=kb)
            await callback.answer()
            return

        if action in {"fb", "tk", "hl", "cut", "live"}:
            user_default_tool[user_id] = action
            awaiting_yt_media.pop(user_id, None)
            awaiting_tk_overlay.pop(user_id, None)
            awaiting_live_logo.pop(user_id, None)
            txt, kb = _build_start_home(user_id, first_name)
            await safe_edit_message(callback.message, txt, reply_markup=kb)
            labels = {
                "fb": ("📘 Facebook Tool চালু হয়েছে!", "📘 **Facebook Tool মোড সক্রিয় হয়েছে!**\nএখন আপনার এডিট করার ভিডিও (১ থেকে ৪টি) পাঠান।"),
                "tk": ("🎵 TikTok 9:16 মোড চালু!", "🎵 **TikTok 9:16 এডিটিং মোড সক্রিয় হয়েছে!**\nএখন আপনার ভিডিও পাঠান (উপরে ওভারলে ও নিচে লেখা সহ বা ছাড়া পার্ট-বাই-পার্ট এডিট করতে পারবেন)।"),
                "hl": ("✨ Facebook হাইলাইট মোড চালু!", "✨ **Facebook স্মার্ট হাইলাইট মোড সক্রিয় হয়েছে!**\nএখন ভিডিও পাঠান — বট সেরা অংশগুলো বেছে ৩/৪/৫/১০ মিনিটের হাইলাইট বানিয়ে দেবে।"),
                "cut": ("✂️ ভিডিও কাটিং ও ট্রিম টুল চালু!", "✂️ **স্মার্ট ভিডিও কাটিং ও ট্রিম টুল সক্রিয় হয়েছে!**\nএখন যেকোনো ভিডিও পাঠান — শুরু ও শেষ থেকে ইচ্ছামতো সময় বাদ দেওয়া বা পার্ট-বাই-পার্ট কাটার জন্য।"),
                "live": ("🔴 লাইভ স্ট্রিম মোড চালু!", "🔴 **লাইভ স্ট্রিমিং মোড সক্রিয় হয়েছে!**\nএখন ভিডিও পাঠান — Stream Key দিয়ে সরাসরি Facebook বা YouTube Live-এ স্ট্রিম করতে পারবেন, সাথে ঘোরাঘুরি করা লেখা ও লোগো ওভারলে!"),
            }
            ans, reply = labels[action]
            await callback.answer(ans)
            await callback.message.reply_text(reply)
            return

        if action == "yt":
            user_default_tool[user_id] = "yt"
            txt, kb = _build_start_home(user_id, first_name)
            await safe_edit_message(callback.message, txt, reply_markup=kb)
            ibg_path, _ = get_user_yt_ibg_paths(user_id)
            if not os.path.isfile(ibg_path):
                awaiting_yt_media[user_id] = "ibg"
                await callback.answer("▶️ YouTube Tool চালু — IBG ভিডিও পাঠান")
                await callback.message.reply_text(
                    "▶️ **YouTube Copyright Tool চালু হয়েছে!**\n\n"
                    "🎞️ **এখন আপনার ডুয়াল-ফ্রেম IBG ভিডিওটি পাঠান:**\n"
                    "*(বট নিজেই ফ্রেম শনাক্ত করবে)*"
                )
            else:
                await callback.answer("▶️ YouTube Copyright Tool সক্রিয়!")
                await callback.message.reply_text(
                    "▶️ **YouTube Copyright Tool মোড সক্রিয়!**\n"
                    "এখন এডিট করার জন্য মূল ভিডিও (১ থেকে ৪টি) পাঠান।"
                )
            return

        if action == "overlay":
            awaiting_bgm.pop(user_id, None)
            awaiting_yt_media.pop(user_id, None)
            awaiting_overlay[user_id] = "both_left"
            await callback.answer("🖼️ বাম পাশের PNG পাঠান")
            await callback.message.reply_text(
                "🖼️ **ওভারলে PNG সেটআপ (১/২)**\n\n"
                "প্রথমে নিচের **বাম পাশের (Left)** PNG ছবিটি পাঠান।\n"
                "*(টিপস: স্বচ্ছ ব্যাকগ্রাউন্ডের জন্য **File / Document** হিসেবে পাঠান)*"
            )
            return

        if action == "music":
            awaiting_overlay.pop(user_id, None)
            if user_default_tool.get(user_id) == "yt":
                awaiting_bgm.pop(user_id, None)
                awaiting_yt_media[user_id] = "yt_bgm"
            else:
                awaiting_yt_media.pop(user_id, None)
                awaiting_bgm[user_id] = True
            await callback.answer("🎵 অডিও / মিউজিক ফাইল পাঠান")
            await callback.message.reply_text(
                "🎵 **ব্যাকগ্রাউন্ড মিউজিক সেটআপ**\n\n"
                "এখন আপনার **মিউজিক / অডিও ফাইল** (MP3 / M4A / WAV / Voice) পাঠান।\n"
                "*(মূল সাউন্ডের সাথে পুরো ভিডিওজুড়ে বারবার রিপিট হয়ে মিক্স হবে)*"
            )
            return

    # চলমান নির্দিষ্ট একটি জব বাতিল করার বাটন
    if data.startswith("cancel_job:"):
        job_id = data.split(":", 1)[1]
        job_info = active_jobs.get(job_id)
        if not job_info:
            await callback.answer("ℹ️ এই কাজটি ইতিমধ্যেই শেষ বা বাতিল হয়েছে।", show_alert=True)
            return
        if job_info["user_id"] != user_id:
            await callback.answer("⛔ এই কাজটি বাতিল করার অনুমতি আপনার নেই।", show_alert=True)
            return
        job_info["cancel_event"].set()
        await callback.answer("🛑 কাজটি বাতিল করা হচ্ছে...")
        return

    msg_key = (callback.message.chat.id, callback.message.id) if callback.message else None
    draft = drafts_by_msg.get(msg_key) if msg_key else None
    if not draft:
        await callback.answer("⚠️ এই ভিডিওটির মেনু মেয়াদোত্তীর্ণ বা ইতিমধ্যে শুরু হয়েছে। অনুগ্রহ করে আবার ভিডিও পাঠান।", show_alert=True)
        return
    if draft.user_id != user_id:
        await callback.answer("⛔ এটি আপনার ভিডিও সেটআপ নয়।", show_alert=True)
        return

    user_active_draft_key[user_id] = msg_key  # সর্বশেষ ব্যবহৃত কার্ড ট্র্যাক করা

    if data.startswith("set_tool:"):
        new_tool = data.split(":", 1)[1]
        if new_tool not in {"fb", "yt", "tk", "hl", "cut", "live"}:
            new_tool = "fb"
        draft.tool_mode = new_tool
        user_default_tool[user_id] = draft.tool_mode
        draft.awaiting_input = None
        awaiting_overlay.pop(user_id, None)
        awaiting_tk_overlay.pop(user_id, None)
        awaiting_live_logo.pop(user_id, None)
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        if draft.tool_mode == "yt" and get_user_yt_bgm_path(user_id) is not None:
            draft.yt_mix_bgm = True
        elif draft.tool_mode == "fb" and get_user_bgm_path(user_id) is not None:
            draft.mix_bgm = True
        elif draft.tool_mode == "tk" and get_user_bgm_path(user_id) is not None:
            draft.tk_mix_bgm = True
        elif draft.tool_mode == "hl" and get_user_bgm_path(user_id) is not None:
            draft.hl_mix_bgm = True

        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)

        if draft.tool_mode == "yt":
            ibg_path, _ = get_user_yt_ibg_paths(user_id)
            if not os.path.isfile(ibg_path):
                awaiting_yt_media[user_id] = "ibg"
                await callback.answer("YouTube Copyright Tool চালু — এখন IBG ভিডিও পাঠান")
                await callback.message.reply_text(
                    "🎞️ **YouTube Copyright Tool — IBG ভিডিও পাঠান:**\n"
                    "আপনার কাস্টমাইজ করা যেকোনো **ডুয়াল-ফ্রেম IBG ভিডিও** পাঠান।\n"
                    "*(বট অটোমেটিক ফ্রেমের মাপ বের করে মূল ভিডিও ক্রপ ও জুম করে বসাবে)*"
                )
            elif get_user_yt_bgm_path(user_id) is None:
                awaiting_yt_media[user_id] = "yt_bgm"
                await callback.answer("YouTube Copyright Tool চালু — চাইলে ব্যাকগ্রাউন্ড মিউজিক পাঠান")
                await callback.message.reply_text(
                    "🎵 **ব্যাকগ্রাউন্ড মিউজিক পাঠান (MP3 / Audio / Voice):**\n"
                    "এটি মূল ভিডিওর সাউন্ডের সাথে পুরো ভিডিওজুড়ে বারবার রিপিট হয়ে মিক্স হবে।\n"
                    "*(মিউজিক ছাড়া এডিট করতে চাইলে সরাসরি উপরের কার্ড থেকে **এডিটিং শুরু করুন** চাপুন)*"
                )
            else:
                await callback.answer("▶️ YouTube Copyright Tool সক্রিয় হয়েছে")
        else:
            mode_ans = {
                "fb": "📘 Facebook Tool সক্রিয় হয়েছে",
                "tk": "🎵 TikTok 9:16 এডিটিং টুল সক্রিয় হয়েছে",
                "hl": "✨ Facebook হাইলাইট টুল সক্রিয় হয়েছে",
                "cut": "✂️ ভিডিও কাটিং টুল সক্রিয় হয়েছে",
                "live": "🔴 লাইভ স্ট্রিমিং মোড সক্রিয় হয়েছে",
            }.get(draft.tool_mode, "সেটআপ আপডেট হয়েছে")
            await callback.answer(mode_ans)

    # ==========================================
    # TikTok 9:16 কলব্যাক হ্যান্ডলার
    # ==========================================
    elif data.startswith("tk_res:"):
        draft.tk_width = int(data.split(":", 1)[1])
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"TikTok কোয়ালিটি {draft.tk_width}p সেট হয়েছে")

    elif data.startswith("tk_split:"):
        mins = int(data.split(":", 1)[1])
        draft.tk_split_minutes = None if mins == 0 else mins
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("TikTok পার্ট কাটার নিয়ম আপডেট হয়েছে")

    elif data == "tk_ask_split":
        draft.awaiting_input = "tk_custom_split"
        await callback.answer()
        await callback.message.reply_text("⏱️ **TikTok-এ কত মিনিট পরপর পার্ট করতে চান?**\nসংখ্যা লিখুন (যেমন: `2`, `4`, `6`):")

    elif data == "tk_toggle_ov":
        draft.tk_use_overlay = not draft.tk_use_overlay
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("উপরের ওভারলে চালু হয়েছে" if draft.tk_use_overlay else "ওভারলে ছাড়াই এডিট হবে")

    elif data == "tk_ask_ov":
        awaiting_overlay.pop(user_id, None)
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        awaiting_tk_overlay[user_id] = True
        await callback.answer("🖼️ TikTok উপরের ওভারলে ছবি পাঠান")
        await callback.message.reply_text(
            "🖼️ **TikTok ভিডিওর উপরের অংশে বসার জন্য ওভারলে ছবি (Photo/PNG) পাঠান:**\n"
            "*(ছবিটি স্বয়ংক্রিয়ভাবে মাঝখানের ভিডিওর ঠিক উপরে সেট হয়ে যাবে)*"
        )

    elif data == "tk_clear_ov":
        ov_p = get_user_tk_overlay_path(user_id)
        if os.path.isfile(ov_p):
            try:
                os.remove(ov_p)
            except OSError:
                pass
        draft.tk_use_overlay = False
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("TikTok ওভারলে ছবি সরানো হয়েছে")

    elif data == "tk_toggle_txt":
        draft.tk_use_text = not draft.tk_use_text
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("নিচের লেখা চালু হয়েছে" if draft.tk_use_text else "লেখা ছাড়াই এডিট হবে")

    elif data == "tk_toggle_date":
        draft.tk_show_date = not draft.tk_show_date
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"অটো তারিখ ({_today_bd_date()}) চালু" if draft.tk_show_date else "অটো তারিখ বন্ধ")

    elif data == "tk_ask_txt":
        draft.awaiting_input = "tk_custom_title"
        await callback.answer()
        await callback.message.reply_text(
            "📝 **TikTok ভিডিওর নিচে কোন লেখা বসাতে চান?**\n"
            "বাংলা/ইংরেজিতে লিখুন (যেমন: `কমলা নিবাস আজকের পর্ব`):\n"
            f"*(অটোমেটিক নিচে `{_today_bd_date()} পার্ট ১` যুক্ত হবে)*"
        )

    elif data == "tk_cycle_sp":
        opts = config.SPEED_OPTIONS
        try:
            idx = next(i for i, v in enumerate(opts) if abs(v - draft.tk_speed) < 0.005)
            draft.tk_speed = opts[(idx + 1) % len(opts)]
        except StopIteration:
            draft.tk_speed = config.DEFAULT_SPEED
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"TikTok স্পিড {draft.tk_speed:.2f}x")

    elif data == "tk_toggle_bgm":
        bgm_p = get_user_bgm_path(user_id)
        if not bgm_p:
            awaiting_overlay.pop(user_id, None)
            awaiting_tk_overlay.pop(user_id, None)
            awaiting_yt_media.pop(user_id, None)
            awaiting_bgm[user_id] = True
            await callback.answer()
            await callback.message.reply_text("🎵 **TikTok ব্যাকগ্রাউন্ড মিউজিক (MP3 / Audio / Voice) পাঠান:**")
            return
        draft.tk_mix_bgm = not draft.tk_mix_bgm
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("মিউজিক মিক্স চালু" if draft.tk_mix_bgm else "মিউজিক মিক্স বন্ধ")

    elif data == "tk_ask_bgm":
        awaiting_overlay.pop(user_id, None)
        awaiting_tk_overlay.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        awaiting_bgm[user_id] = True
        await callback.answer()
        await callback.message.reply_text("🎵 **ব্যাকগ্রাউন্ড মিউজিক (MP3 / M4A / Audio / Voice) পাঠান:**")

    elif data.startswith("tk_bgm_vol:"):
        draft.tk_bgm_volume = float(data.split(":", 1)[1])
        draft.tk_mix_bgm = True
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"মিউজিক ভলিউম {int(round(draft.tk_bgm_volume * 100))}%")

    elif data == "tk_toggle_vo":
        opts = config.VOICE_MODE_OPTIONS
        cur = draft.tk_voice_mode if draft.tk_voice_mode in opts else config.DEFAULT_VOICE_MODE
        next_m = opts[(opts.index(cur) + 1) % len(opts)]
        draft.tk_voice_mode = next_m
        draft.tk_vocal_focus = next_m != "off"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"ভয়েস চেঞ্জ: {_voice_mode_label(draft.tk_voice_mode, draft.tk_vocal_focus)}")

    elif data == "tk_toggle_zm":
        opts = config.ZOOM_MODE_OPTIONS
        cur = draft.tk_zoom_mode if draft.tk_zoom_mode in opts else config.DEFAULT_ZOOM_MODE
        draft.tk_zoom_mode = opts[(opts.index(cur) + 1) % len(opts)]
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"জুম: {_zoom_mode_label(draft.tk_zoom_mode)}")

    elif data == "tk_toggle_mr":
        draft.tk_mirror = not draft.tk_mirror
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("মিরর চালু" if draft.tk_mirror else "মিরর বন্ধ")

    # ==========================================
    # Facebook স্মার্ট হাইলাইট টুল কলব্যাক হ্যান্ডলার
    # ==========================================
    elif data.startswith("hl_dur:"):
        draft.hl_minutes = int(data.split(":", 1)[1])
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"হাইলাইট দৈর্ঘ্য {draft.hl_minutes} মিনিট সেট হয়েছে")

    elif data.startswith("hl_style:"):
        st = data.split(":", 1)[1]
        draft.hl_style = "raw" if st == "raw" else "fb"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("Facebook ১:১ ফ্রেম নির্বাচিত" if draft.hl_style == "fb" else "অরিজিনাল ফ্রেম নির্বাচিত")

    elif data.startswith("hl_res:"):
        draft.hl_canvas_size = int(data.split(":", 1)[1])
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"কোয়ালিটি {draft.hl_canvas_size}p সেট হয়েছে")

    elif data == "hl_toggle_ov":
        draft.hl_use_overlays = not draft.hl_use_overlays
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("হাইলাইট ওভারলে চালু" if draft.hl_use_overlays else "ওভারলে ছাড়াই হাইলাইট হবে")

    elif data == "hl_toggle_txt":
        draft.hl_use_text = not draft.hl_use_text
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("উপরের লেখা চালু" if draft.hl_use_text else "লেখা ছাড়াই হাইলাইট হবে")

    elif data == "hl_ask_txt":
        draft.awaiting_input = "hl_custom_title"
        await callback.answer()
        await callback.message.reply_text("📝 **হাইলাইট ভিডিওর উপরে কোন বাংলা টেক্সট বসাতে চান?** লিখুন:")

    elif data == "hl_cycle_sp":
        opts = config.SPEED_OPTIONS
        try:
            idx = next(i for i, v in enumerate(opts) if abs(v - draft.hl_speed) < 0.005)
            draft.hl_speed = opts[(idx + 1) % len(opts)]
        except StopIteration:
            draft.hl_speed = config.DEFAULT_SPEED
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"হাইলাইট স্পিড {draft.hl_speed:.2f}x")

    elif data == "hl_toggle_bgm":
        bgm_p = get_user_bgm_path(user_id)
        if not bgm_p:
            awaiting_overlay.pop(user_id, None)
            awaiting_tk_overlay.pop(user_id, None)
            awaiting_yt_media.pop(user_id, None)
            awaiting_bgm[user_id] = True
            await callback.answer()
            await callback.message.reply_text("🎵 **হাইলাইট ব্যাকগ্রাউন্ড মিউজিক (MP3 / Audio) পাঠান:**")
            return
        draft.hl_mix_bgm = not draft.hl_mix_bgm
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("মিউজিক মিক্স চালু" if draft.hl_mix_bgm else "মিউজিক মিক্স বন্ধ")

    elif data == "hl_ask_bgm":
        awaiting_overlay.pop(user_id, None)
        awaiting_tk_overlay.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        awaiting_bgm[user_id] = True
        await callback.answer()
        await callback.message.reply_text("🎵 **ব্যাকগ্রাউন্ড মিউজিক (MP3 / M4A / Audio) পাঠান:**")

    elif data.startswith("hl_bgm_vol:"):
        draft.hl_bgm_volume = float(data.split(":", 1)[1])
        draft.hl_mix_bgm = True
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"মিউজিক ভলিউম {int(round(draft.hl_bgm_volume * 100))}%")

    elif data == "hl_toggle_vo":
        opts = config.VOICE_MODE_OPTIONS
        cur = draft.hl_voice_mode if draft.hl_voice_mode in opts else config.DEFAULT_VOICE_MODE
        next_m = opts[(opts.index(cur) + 1) % len(opts)]
        draft.hl_voice_mode = next_m
        draft.hl_vocal_focus = next_m != "off"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"ভয়েস চেঞ্জ: {_voice_mode_label(draft.hl_voice_mode, draft.hl_vocal_focus)}")

    elif data == "hl_toggle_zm":
        opts = config.ZOOM_MODE_OPTIONS
        cur = draft.hl_zoom_mode if draft.hl_zoom_mode in opts else config.DEFAULT_ZOOM_MODE
        draft.hl_zoom_mode = opts[(opts.index(cur) + 1) % len(opts)]
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"জুম: {_zoom_mode_label(draft.hl_zoom_mode)}")

    elif data == "hl_toggle_mr":
        draft.hl_mirror = not draft.hl_mirror
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("মিরর চালু" if draft.hl_mirror else "মিরর বন্ধ")

    # ==========================================
    # ডেডিকেটেড ভিডিও কাটিং ও শুরু/শেষ ট্রিম কলব্যাক হ্যান্ডলার
    # ==========================================
    elif data.startswith("trim_start:"):
        sec = max(0.0, float(data.split(":", 1)[1]))
        if draft.tg_duration > 0 and (sec + draft.trim_end_sec) >= (draft.tg_duration - 1.0):
            await callback.answer("⚠️ শুরু ও শেষ মিলিয়ে ভিডিওর চেয়ে বেশি কাটা যাবে না!", show_alert=True)
            return
        draft.trim_start_sec = sec
        _sync_auto_cut_mode(draft)
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(
            "শুরু কাটা বন্ধ করা হয়েছে" if sec <= 0.05 else f"শুরু থেকে {_format_trim_bn(sec)} বাদ দেওয়া হবে"
        )

    elif data.startswith("trim_end:"):
        sec = max(0.0, float(data.split(":", 1)[1]))
        if draft.tg_duration > 0 and (draft.trim_start_sec + sec) >= (draft.tg_duration - 1.0):
            await callback.answer("⚠️ শুরু ও শেষ মিলিয়ে ভিডিওর চেয়ে বেশি কাটা যাবে না!", show_alert=True)
            return
        draft.trim_end_sec = sec
        _sync_auto_cut_mode(draft)
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(
            "শেষ কাটা বন্ধ করা হয়েছে" if sec <= 0.05 else f"শেষ থেকে {_format_trim_bn(sec)} বাদ দেওয়া হবে"
        )

    elif data.startswith("move_end:"):
        sec = max(0.0, float(data.split(":", 1)[1]))
        if draft.tg_duration > 0:
            kept_est = draft.tg_duration - draft.trim_start_sec - draft.trim_end_sec
            if sec > 0.05 and sec >= (kept_est - 0.5):
                await callback.answer("⚠️ বাকি ভিডিওর চেয়ে বেশি অংশ সামনে আনা যাবে না!", show_alert=True)
                return
        draft.move_end_sec = sec
        _sync_auto_cut_mode(draft)
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(
            "শেষ থেকে সামনে আনা বন্ধ করা হয়েছে" if sec <= 0.05 else f"শেষের {_format_trim_bn(sec)} কেটে সামনে আনা হবে"
        )

    elif data.startswith("ask_trim:"):
        side = data.split(":", 1)[1]
        if side == "start":
            draft.awaiting_input = "trim_start_sec"
            await callback.answer()
            await callback.message.reply_text(
                "⏩ **ভিডিওর শুরু থেকে কতটুকু কেটে বাদ দিতে চান?**\n"
                "আপনার পছন্দমতো সময় লিখে পাঠান:\n"
                "• যেমন: `5` (৫ সেকেন্ড) বা `10` (১০ সেকেন্ড)\n"
                "• অথবা `1:10` / `1m 10s` / `১ মিনিট ১০ সেকেন্ড`\n"
                "• বন্ধ করতে চাইলে লিখুন: `0`"
            )
        elif side == "move_end":
            draft.awaiting_input = "trim_move_end_sec"
            await callback.answer()
            await callback.message.reply_text(
                "🔁 **শেষ থেকে কাটার পর বাকি অংশের শেষ থেকে কতটুকু কেটে একদম সামনে (শুরুতে) আনতে চান?**\n"
                "আপনার পছন্দমতো সময় লিখে পাঠান:\n"
                "• যেমন: `30` (৩০ সেকেন্ড), `1:00` (১ মিনিট), `1m 30s`, `২ মিনিট`\n"
                "• বন্ধ করতে চাইলে লিখুন: `0`"
            )
        elif side == "combo":
            draft.awaiting_input = "trim_combo"
            await callback.answer()
            await callback.message.reply_text(
                "✏️ **একসাথে ৩টি সময় দিন (কমা `,` বা স্পেস দিয়ে):**\n"
                "`শুরু_কাটা, শেষ_কাটা, শেষ_থেকে_সামনে`\n\n"
                "• উদাহরণ: `10, 1:00, 1:30`\n"
                "  *(শুরু থেকে ১০সে. বাদ, শেষ থেকে ১মি. বাদ, তারপর বাকি শেষের ১মি ৩০সে. সামনে আনবে)*\n"
                "• উদাহরণ: `0 1m 45s` *(শুরু বাদ নেই, শেষ থেকে ১মি. বাদ, শেষের ৪৫সে. সামনে)*\n"
                "• সব বন্ধ করতে লিখুন: `0, 0, 0`"
            )
        else:
            draft.awaiting_input = "trim_end_sec"
            await callback.answer()
            await callback.message.reply_text(
                "⏪ **ভিডিওর শেষ (লাস্ট) থেকে কতটুকু কেটে বাদ দিতে চান?**\n"
                "আপনার পছন্দমতো সময় লিখে পাঠান:\n"
                "• যেমন: `1:10` বা `1m 10s` বা `১ মিনিট ১০ সেকেন্ড`\n"
                "• অথবা `15` (১৫ সেকেন্ড), `45` (৪৫ সেকেন্ড)\n"
                "• বন্ধ করতে চাইলে লিখুন: `0`"
            )

    elif data.startswith("cut_min:"):
        mins = int(data.split(":", 1)[1])
        draft.cut_minutes = None if mins <= 0 else mins
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(
            "পুরো বাকি অংশ একসাথে (ভাগ ছাড়া) আপলোড হবে"
            if draft.cut_minutes is None
            else f"প্রতি {draft.cut_minutes} মিনিট করে কাটা হবে"
        )

    elif data == "cut_ask_min":
        draft.awaiting_input = "cut_custom_split"
        await callback.answer()
        await callback.message.reply_text("✂️ **কত মিনিট পরপর ভিডিও কাটতে চান?**\nসংখ্যা লিখে পাঠান (যেমন: `4`, `7`, `12`):")

    elif data == "cut_toggle_fast":
        draft.cut_fast_copy = not draft.cut_fast_copy
        draft.cut_fast_copy_manual = True
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("⚡ আল্ট্রা-ফাস্ট কপি মোড (≤৫ সে.) চালু" if draft.cut_fast_copy else "🎯 ফুল রি-এনকোড মোড চালু")

    # ==========================================
    # লাইভ স্ট্রিমিং কলব্যাক হ্যান্ডলার
    # ==========================================
    elif data.startswith("live_plat:"):
        plat = data.split(":", 1)[1]
        if plat in config.LIVE_PLATFORM_OPTIONS:
            draft.live_platform = plat
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"প্ল্যাটফর্ম: {_live_platform_label(draft.live_platform)}")

    elif data.startswith("live_ask_key:"):
        plat = data.split(":", 1)[1]
        if plat not in ("fb", "yt"):
            await callback.answer("অবৈধ প্ল্যাটফর্ম", show_alert=True)
            return
        draft.awaiting_input = f"live_{plat}_key"
        plat_name = "Facebook Live" if plat == "fb" else "YouTube Live"
        await callback.answer(f"{plat_name} Stream Key দিন")
        await callback.message.reply_text(
            f"🔑 **আপনার {plat_name} Stream Key টি লিখে পাঠান:**\n"
            "*(নিরাপত্তার জন্য Key সেভ হওয়ার পর মেসেজটি মুছে ফেলা হবে ও লগে কোথাও দেখানো হবে না)*"
        )

    elif data.startswith("live_del_key:"):
        plat = data.split(":", 1)[1]
        if plat in ("fb", "yt"):
            delete_live_key(user_id, plat)
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("🗑️ Stream Key মুছে ফেলা হয়েছে")

    elif data == "live_toggle_text":
        draft.live_use_text = not draft.live_use_text
        if draft.live_use_text and not draft.live_text.strip():
            draft.awaiting_input = "live_text"
            text, keyboard = build_setup_text_and_keyboard(draft)
            await safe_edit_message(callback.message, text, reply_markup=keyboard)
            await callback.answer("✍️ এখন লেখাটি লিখে পাঠান")
            await callback.message.reply_text(
                "✍️ **ভিডিওর উপর যে লেখাটি ঘোরাঘুরি করবে তা লিখে পাঠান:**\n"
                "*(বাংলা বা ইংরেজি — যেমন: `আমাদের লাইভে স্বাগতম!`)*"
            )
            return
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("✍️ ওভারলে লেখা চালু" if draft.live_use_text else "✍️ ওভারলে লেখা বন্ধ")

    elif data == "live_ask_text":
        draft.awaiting_input = "live_text"
        await callback.answer("✍️ ওভারলে লেখা পাঠান")
        await callback.message.reply_text(
            "✍️ **ভিডিওর উপর যে লেখাটি ঘোরাঘুরি করবে তা লিখে পাঠান:**\n"
            "*(বাংলা বা ইংরেজি — সর্বোচ্চ ৩ লাইন)*"
        )

    elif data.startswith("live_motion:"):
        mot = data.split(":", 1)[1]
        if mot in config.LIVE_TEXT_MOTION_OPTIONS:
            draft.live_text_motion = mot
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"গতি: {_live_motion_label(draft.live_text_motion)}")

    elif data == "live_toggle_logo":
        if not draft.live_use_logo and not os.path.isfile(get_live_logo_path(user_id)):
            awaiting_live_logo[user_id] = True
            await callback.answer("📤 আগে লোগো ছবি পাঠান")
            await callback.message.reply_text(
                "🖼️ **লাইভ স্ট্রিম লোগো/ছবি পাঠান:**\n"
                "*(PNG বা JPG — File হিসেবে পাঠালে স্বচ্ছ ব্যাকগ্রাউন্ড ঠিক থাকবে)*"
            )
            return
        draft.live_use_logo = not draft.live_use_logo
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("🖼️ লোগো চালু" if draft.live_use_logo else "🖼️ লোগো বন্ধ")

    elif data == "live_ask_logo":
        awaiting_live_logo[user_id] = True
        await callback.answer("📤 লোগো ছবি পাঠান")
        await callback.message.reply_text(
            "🖼️ **ভিডিওর উপরে যে ছবি/লোগোটি বসাতে চান তা পাঠান:**\n"
            "*(File/Document হিসেবে PNG পাঠালে সবচেয়ে পরিষ্কার দেখাবে)*"
        )

    elif data.startswith("live_qual:"):
        q = data.split(":", 1)[1]
        if q in config.LIVE_QUALITY_OPTIONS:
            draft.live_quality = q
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"কোয়ালিটি: {_live_quality_label(draft.live_quality)}")

    elif data == "live_toggle_loop":
        draft.live_loop = not draft.live_loop
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("🔁 লুপ চালু (একটানা লাইভ)" if draft.live_loop else "▶️ ভিডিও একবার লাইভ হবে")

    elif data.startswith("yt_res:"):
        draft.yt_height = int(data.split(":", 1)[1])
        awaiting_yt_media.pop(user_id, None)
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("অরিজিনাল IBG সাইজ সেট হয়েছে" if draft.yt_height <= 0 else f"আউটপুট {draft.yt_height}p সেট হয়েছে")

    elif data.startswith("yt_side:"):
        draft.yt_side = "right" if data.split(":", 1)[1] == "right" else "left"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("ডান ফ্রেম নির্বাচিত" if draft.yt_side == "right" else "বাম ফ্রেম নির্বাচিত")

    elif data == "yt_cycle_speed":
        opts = config.YT_SPEED_OPTIONS
        try:
            idx = next(i for i, v in enumerate(opts) if abs(v - draft.yt_speed) < 0.005)
            draft.yt_speed = opts[(idx + 1) % len(opts)]
        except StopIteration:
            draft.yt_speed = opts[0]
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"স্পিড {draft.yt_speed:.2f}x সেট হয়েছে")

    elif data == "yt_toggle_bgm":
        yt_bgm = get_user_yt_bgm_path(user_id)
        if not yt_bgm:
            awaiting_yt_media[user_id] = "yt_bgm"
            await callback.answer()
            await callback.message.reply_text("🎵 **YouTube ব্যাকগ্রাউন্ড মিউজিক (MP3 / Audio / Voice) পাঠান:**")
            return
        draft.yt_mix_bgm = not draft.yt_mix_bgm
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("ব্যাকগ্রাউন্ড মিউজিক চালু হয়েছে" if draft.yt_mix_bgm else "ব্যাকগ্রাউন্ড মিউজিক বন্ধ হয়েছে")

    elif data.startswith("yt_bgm_vol:"):
        draft.yt_bgm_volume = float(data.split(":", 1)[1])
        draft.yt_mix_bgm = True
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"মিউজিক ভলিউম {int(round(draft.yt_bgm_volume * 100))}% সেট হয়েছে")

    elif data == "yt_toggle_vocal":
        opts = config.VOICE_MODE_OPTIONS
        cur = draft.yt_voice_mode if draft.yt_voice_mode in opts else config.YT_DEFAULT_VOICE_MODE
        next_mode = opts[(opts.index(cur) + 1) % len(opts)]
        draft.yt_voice_mode = next_mode
        draft.yt_vocal_focus = next_mode != "off"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"অডিও মোড: {_voice_mode_label(draft.yt_voice_mode, draft.yt_vocal_focus)}")

    elif data == "yt_toggle_mcn_crop":
        draft.yt_mcn_crop = not draft.yt_mcn_crop
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("MCN এজ ক্রপ চালু হয়েছে" if draft.yt_mcn_crop else "MCN এজ ক্রপ বন্ধ হয়েছে")

    elif data == "yt_toggle_zoom":
        opts = config.ZOOM_MODE_OPTIONS
        cur = draft.yt_zoom_mode if draft.yt_zoom_mode in opts else config.DEFAULT_ZOOM_MODE
        draft.yt_zoom_mode = opts[(opts.index(cur) + 1) % len(opts)]
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"জুম-ইন/আউট: {_zoom_mode_label(draft.yt_zoom_mode)}")

    elif data == "yt_toggle_mirror":
        draft.yt_mirror = not draft.yt_mirror
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("মিরর চালু হয়েছে" if draft.yt_mirror else "মিরর বন্ধ হয়েছে")

    elif data == "yt_cycle_cb":
        modes = ["middle", "before_2m", "end", "intro", "frame2", "overlay"]
        draft.yt_cb_mode = modes[(modes.index(draft.yt_cb_mode) + 1) % len(modes)] if draft.yt_cb_mode in modes else "middle"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"Country Blocker: {_yt_mode_label(draft.yt_cb_mode)}")

    elif data.startswith("yt_cb_pos:"):
        pos = data.split(":", 1)[1]
        if pos in {"middle", "before_2m", "end", "intro", "frame2", "overlay"}:
            draft.yt_cb_mode = pos
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"Country Blocker: {_yt_mode_label(draft.yt_cb_mode)}")

    elif data == "yt_cycle_myvid":
        modes = ["end", "middle", "before_2m", "intro", "frame2"]
        draft.yt_myvid_mode = modes[(modes.index(draft.yt_myvid_mode) + 1) % len(modes)] if draft.yt_myvid_mode in modes else "end"
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"My Video: {_yt_mode_label(draft.yt_myvid_mode)}")

    elif data.startswith("yt_myvid_pos:"):
        pos = data.split(":", 1)[1]
        if pos in {"middle", "before_2m", "end", "intro", "frame2"}:
            draft.yt_myvid_mode = pos
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"My Video: {_yt_mode_label(draft.yt_myvid_mode)}")

    elif data.startswith("ask_yt:"):
        kind = data.split(":", 1)[1]
        awaiting_overlay.pop(user_id, None)
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media[user_id] = kind
        await callback.answer()
        prompts = {
            "ibg": "🎞️ **আপনার ডুয়াল-ফ্রেম IBG ভিডিওটি পাঠান:**\n*(এটি সেভ থাকবে এবং মূল ভিডিও এর একপাশের ফ্রেম পুরোপুরি ভরাবে)*",
            "yt_bgm": "🎵 **ব্যাকগ্রাউন্ড মিউজিক (MP3 / Audio / Voice) পাঠান:**\n*(মূল সাউন্ডের সাথে মিশে পুরো ভিডিওজুড়ে বারবার রিপিট হবে)*",
            "cb": "🛡️ **ঐচ্ছিক Country Blocker Video পাঠান:**\n*(ভিডিওর মাঝখানে, শেষের ২ মিনিট আগে বা একদম লাস্টে — যেভাবে খুশি লাগাতে পারবেন। বাতিল করতে `/cancel`)*",
            "myvid": "🎥 **ঐচ্ছিক My Video পাঠান:**\n*(একদম লাস্টে, মাঝখানে বা শেষের ২ মিনিট আগে — Country Blocker-এর সাথে একত্রে ব্যবহার করতে পারবেন। বাতিল করতে `/cancel`)*",
        }
        await callback.message.reply_text(prompts.get(kind, "ফাইল পাঠান:"))

    elif data.startswith("clear_yt:"):
        kind = data.split(":", 1)[1]
        awaiting_yt_media.pop(user_id, None)
        target = get_user_yt_cb_path(user_id) if kind == "cb" else get_user_yt_myvid_path(user_id)
        if os.path.isfile(target):
            try:
                os.remove(target)
            except OSError:
                pass
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("ভিডিওটি সরানো হয়েছে")

    elif data.startswith("set_speed:"):
        draft.speed = float(data.split(":", 1)[1])
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"স্পিড {draft.speed:.2f}x সেট করা হয়েছে")

    elif data.startswith("set_res:"):
        draft.canvas_size = int(data.split(":", 1)[1])
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"কোয়ালিটি {draft.canvas_size}p সেট করা হয়েছে")

    elif data.startswith("set_split:"):
        mins = int(data.split(":", 1)[1])
        draft.split_minutes = None if mins == 0 else mins
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer("ভিডিও কাটার নিয়ম আপডেট হয়েছে")

    elif data == "ask_custom_split":
        draft.awaiting_input = "custom_split"
        await callback.answer()
        await callback.message.reply_text(
            "⏱️ **কত মিনিট পরপর ভিডিও ভাগ করতে চান?**\n"
            "একটি সংখ্যা লিখে পাঠান (যেমন: `8` বা `12` বা `25`):"
        )

    elif data == "ask_custom_title":
        draft.awaiting_input = "custom_title"
        await callback.answer()
        await callback.message.reply_text(
            "📝 **ভিডিওর উপরের কালো অংশে কোন বাংলা টেক্সট বসাতে চান?**\n"
            "টেক্সটটি লিখে পাঠান (যেমন: `আজকের পর্ব`):\n"
            "*(বিঃদ্রঃ ভিডিও ভাগ করলে প্রতিটি অংশে অটোমেটিক `পার্ট ,1`, `পার্ট ,2` যুক্ত হবে)*"
        )

    elif data.startswith("ask_overlay:"):
        side = data.split(":", 1)[1]
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        awaiting_overlay[user_id] = side
        await callback.answer()
        side_bn = "বাম পাশের (Left)" if side == "left" else "ডান পাশের (Right)"
        await callback.message.reply_text(
            f"🖼️ **নিচের {side_bn} PNG ওভারলে ছবিটি পাঠান:**\n"
            "*(টিপস: ব্যাকগ্রাউন্ড স্বচ্ছ/Transparent রাখতে File বা Document হিসেবে পাঠান)*"
        )

    elif data == "toggle_bgm":
        bgm_path = get_user_bgm_path(user_id)
        if not bgm_path:
            awaiting_overlay.pop(user_id, None)
            awaiting_yt_media.pop(user_id, None)
            awaiting_bgm[user_id] = True
            await callback.answer()
            await callback.message.reply_text(
                "🎵 **ব্যাকগ্রাউন্ড মিউজিক (MP3 / Audio / Voice) পাঠান:**\n"
                "*(এটি মূল ভয়েসের সাথে কম ভলিউমে বারবার রিপিট হয়ে মিক্স হবে)*"
            )
            return
        draft.mix_bgm = not draft.mix_bgm
        if draft.mix_bgm:
            draft.vocal_focus = True
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(
            "ব্যাকগ্রাউন্ড মিউজিক ও ভোকাল ক্লিয়ার চালু হয়েছে" if draft.mix_bgm else "ব্যাকগ্রাউন্ড মিউজিক বন্ধ করা হয়েছে"
        )

    elif data == "ask_bgm":
        awaiting_overlay.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        awaiting_bgm[user_id] = True
        await callback.answer()
        await callback.message.reply_text(
            "🎵 **কপিরাইট-ফ্রি ব্যাকগ্রাউন্ড মিউজিক পাঠান:**\n"
            "যেকোনো MP3, M4A, WAV অডিও ফাইল বা Voice মেসেজ পাঠালে সেটিই মূল ভয়েসের পেছনে বারবার রিপিট হয়ে মিক্স হবে।"
        )

    elif data.startswith("set_bgm_vol:"):
        draft.bgm_volume = float(data.split(":", 1)[1])
        draft.mix_bgm = True
        draft.vocal_focus = True
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"মিউজিক ভলিউম {int(round(draft.bgm_volume * 100))}% সেট হয়েছে")

    elif data == "toggle_vocal":
        opts = config.VOICE_MODE_OPTIONS
        cur = draft.voice_mode if draft.voice_mode in opts else config.DEFAULT_VOICE_MODE
        next_mode = opts[(opts.index(cur) + 1) % len(opts)]
        draft.voice_mode = next_mode
        draft.vocal_focus = next_mode != "off"
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"ভয়েস চেঞ্জ: {_voice_mode_label(draft.voice_mode, draft.vocal_focus)}")

    elif data == "toggle_zoom":
        opts = config.ZOOM_MODE_OPTIONS
        cur = draft.zoom_mode if draft.zoom_mode in opts else config.DEFAULT_ZOOM_MODE
        draft.zoom_mode = opts[(opts.index(cur) + 1) % len(opts)]
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(f"জুম-ইন/আউট: {_zoom_mode_label(draft.zoom_mode)}")

    elif data == "toggle_mirror":
        draft.mirror_video = not draft.mirror_video
        draft.awaiting_input = None
        text, keyboard = build_setup_text_and_keyboard(draft)
        await safe_edit_message(callback.message, text, reply_markup=keyboard)
        await callback.answer(
            "ভিডিও মিরর চালু হয়েছে" if draft.mirror_video else "ভিডিও মিরর বন্ধ করা হয়েছে"
        )

    elif data == "cancel_draft":
        if msg_key:
            drafts_by_msg.pop(msg_key, None)
        if user_active_draft_key.get(user_id) == msg_key:
            user_active_draft_key.pop(user_id, None)
        awaiting_overlay.pop(user_id, None)
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        await safe_edit_message(callback.message, "❌ ভিডিও এডিটিং বাতিল করা হয়েছে।")
        await _refresh_user_drafts(client, user_id)
        await callback.answer("বাতিল করা হয়েছে")

    elif data == "sync_draft_settings":
        pending = _get_user_pending_drafts(user_id)
        updated = 0
        for other in pending:
            if other is draft:
                continue
            other.tool_mode = draft.tool_mode
            other.speed = draft.speed
            other.canvas_size = draft.canvas_size
            other.split_minutes = draft.split_minutes
            other.title_text = draft.title_text
            other.mix_bgm = draft.mix_bgm
            other.bgm_volume = draft.bgm_volume
            other.vocal_focus = draft.vocal_focus
            other.voice_mode = draft.voice_mode
            other.zoom_mode = draft.zoom_mode
            other.mirror_video = draft.mirror_video
            other.yt_height = draft.yt_height
            other.yt_side = draft.yt_side
            other.yt_speed = draft.yt_speed
            other.yt_mix_bgm = draft.yt_mix_bgm
            other.yt_bgm_volume = draft.yt_bgm_volume
            other.yt_vocal_focus = draft.yt_vocal_focus
            other.yt_voice_mode = draft.yt_voice_mode
            other.yt_zoom_mode = draft.yt_zoom_mode
            other.yt_mcn_crop = draft.yt_mcn_crop
            other.yt_mirror = draft.yt_mirror
            other.yt_cb_mode = draft.yt_cb_mode
            other.yt_myvid_mode = draft.yt_myvid_mode
            other.tk_width = draft.tk_width
            other.tk_split_minutes = draft.tk_split_minutes
            other.tk_use_overlay = draft.tk_use_overlay
            other.tk_use_text = draft.tk_use_text
            other.tk_show_date = draft.tk_show_date
            other.tk_title_text = draft.tk_title_text
            other.tk_speed = draft.tk_speed
            other.tk_mix_bgm = draft.tk_mix_bgm
            other.tk_bgm_volume = draft.tk_bgm_volume
            other.tk_vocal_focus = draft.tk_vocal_focus
            other.tk_voice_mode = draft.tk_voice_mode
            other.tk_zoom_mode = draft.tk_zoom_mode
            other.tk_mirror = draft.tk_mirror
            other.hl_minutes = draft.hl_minutes
            other.hl_style = draft.hl_style
            other.hl_canvas_size = draft.hl_canvas_size
            other.hl_use_overlays = draft.hl_use_overlays
            other.hl_use_text = draft.hl_use_text
            other.hl_title_text = draft.hl_title_text
            other.hl_speed = draft.hl_speed
            other.hl_mix_bgm = draft.hl_mix_bgm
            other.hl_bgm_volume = draft.hl_bgm_volume
            other.hl_vocal_focus = draft.hl_vocal_focus
            other.hl_voice_mode = draft.hl_voice_mode
            other.hl_zoom_mode = draft.hl_zoom_mode
            other.hl_mirror = draft.hl_mirror
            other.cut_minutes = draft.cut_minutes
            other.cut_fast_copy = draft.cut_fast_copy
            other.cut_fast_copy_manual = draft.cut_fast_copy_manual
            other.trim_start_sec = draft.trim_start_sec
            other.trim_end_sec = draft.trim_end_sec
            other.move_end_sec = draft.move_end_sec
            other.live_platform = draft.live_platform
            other.live_quality = draft.live_quality
            other.live_loop = draft.live_loop
            other.live_use_text = draft.live_use_text
            other.live_text = draft.live_text
            other.live_text_motion = draft.live_text_motion
            other.live_use_logo = draft.live_use_logo
            updated += 1
        await _refresh_user_drafts(client, user_id, exclude_key=msg_key)
        await callback.answer(f"✅ এই সেটিংস {updated}টি অন্য ভিডিও কার্ডে প্রয়োগ হয়েছে!")

    elif data == "start_job":
        if draft.tool_mode == "yt":
            ibg_path, _ = get_user_yt_ibg_paths(user_id)
            if not os.path.isfile(ibg_path):
                awaiting_yt_media[user_id] = "ibg"
                await callback.answer("আগে IBG ভিডিও দিন!", show_alert=True)
                await callback.message.reply_text(
                    "⛔ **IBG ভিডিও ছাড়া YouTube Copyright Tool শুরু হবে না!**\n\n"
                    "🎞️ **এখন আপনার ডুয়াল-ফ্রেম IBG ভিডিওটি পাঠান:**"
                )
                return
        elif draft.tool_mode == "fb":
            has_left, has_right, _, _ = get_overlay_status(user_id)
            if not (has_left and has_right):
                if not has_left and not has_right:
                    awaiting_overlay[user_id] = "both_left"
                    prompt = (
                        "⛔ **ওভারলে PNG ছাড়া এডিট শুরু হবে না!**\n\n"
                        "🖼️ **১/২: প্রথমে নিচের বাম পাশের (Left) PNG ছবিটি পাঠান:**\n"
                        "*(File/Document হিসেবে পাঠালে স্বচ্ছ ব্যাকগ্রাউন্ড ঠিক থাকবে)*"
                    )
                elif not has_left:
                    awaiting_overlay[user_id] = "left"
                    prompt = (
                        "⛔ **বাম পাশের (Left) PNG ওভারলে পাওয়া যায়নি!**\n\n"
                        "🖼️ **অনুগ্রহ করে বাম পাশের PNG ছবিটি পাঠান:**"
                    )
                else:
                    awaiting_overlay[user_id] = "right"
                    prompt = (
                        "⛔ **ডান পাশের (Right) PNG ওভারলে পাওয়া যায়নি!**\n\n"
                        "🖼️ **অনুগ্রহ করে ডান পাশের PNG ছবিটি পাঠান:**"
                    )
                await callback.answer("আগে বাম ও ডান PNG ওভারলে দিন!", show_alert=True)
                await callback.message.reply_text(prompt)
                return

            if draft.mix_bgm and not get_user_bgm_path(user_id):
                awaiting_bgm[user_id] = True
                await callback.answer("মিউজিক মিক্সিং চালু করেছেন, আগে মিউজিক ফাইল পাঠান!", show_alert=True)
                await callback.message.reply_text(
                    "🎵 **ব্যাকগ্রাউন্ড মিউজিক পাওয়া যায়নি!**\n"
                    "অনুগ্রহ করে কপিরাইট-ফ্রি মিউজিক (MP3/Audio) পাঠান, অথবা সেটআপ থেকে মিউজিক মিক্স বন্ধ করুন।"
                )
                return
        elif draft.tool_mode == "cut":
            if (
                not draft.cut_minutes
                and draft.trim_start_sec <= 0.05
                and draft.trim_end_sec <= 0.05
                and draft.move_end_sec <= 0.05
            ):
                await callback.answer(
                    "আগে শুরু/শেষ কাটা, সামনে আনা অথবা পার্ট মিনিট বেছে নিন!",
                    show_alert=True,
                )
                return

        elif draft.tool_mode == "live":
            keys = load_live_keys(user_id)
            if draft.live_platform in ("fb", "both") and not keys["fb"]:
                draft.awaiting_input = "live_fb_key"
                await callback.answer("আগে Facebook Stream Key দিন!", show_alert=True)
                await callback.message.reply_text(
                    "🔑 **Facebook Live Stream Key পাওয়া যায়নি!**\n"
                    "এখন আপনার **Facebook Stream Key** টি লিখে পাঠান:"
                )
                return
            if draft.live_platform in ("yt", "both") and not keys["yt"]:
                draft.awaiting_input = "live_yt_key"
                await callback.answer("আগে YouTube Stream Key দিন!", show_alert=True)
                await callback.message.reply_text(
                    "🔑 **YouTube Live Stream Key পাওয়া যায়নি!**\n"
                    "এখন আপনার **YouTube Stream Key** টি লিখে পাঠান:"
                )
                return

        if msg_key:
            drafts_by_msg.pop(msg_key, None)
        if user_active_draft_key.get(user_id) == msg_key:
            user_active_draft_key.pop(user_id, None)
        awaiting_overlay.pop(user_id, None)
        awaiting_tk_overlay.pop(user_id, None)
        awaiting_live_logo.pop(user_id, None)
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)
        job_id = uuid.uuid4().hex[:8]
        await callback.answer("🚀 কাজ শুরু হচ্ছে!")
        asyncio.create_task(run_video_pipeline(client, callback.message, draft, job_id=job_id))
        await _refresh_user_drafts(client, user_id)

    elif data == "start_all_jobs":
        pending = _get_user_pending_drafts(user_id)
        if not pending:
            await callback.answer("⚠️ শুরু করার মতো কোনো ভিডিও নেই।", show_alert=True)
            return

        ibg_path, _ = get_user_yt_ibg_paths(user_id)
        has_ibg = os.path.isfile(ibg_path)
        has_left, has_right, _, _ = get_overlay_status(user_id)
        has_fb_bgm = get_user_bgm_path(user_id) is not None

        ready_drafts: list[JobDraft] = []
        blocked_reasons: list[str] = []
        for d in pending:
            if d.tool_mode == "yt" and not has_ibg:
                blocked_reasons.append("IBG ভিডিও দেওয়া হয়নি")
                continue
            if d.tool_mode == "fb" and not (has_left and has_right):
                blocked_reasons.append("Facebook ওভারলে PNG দেওয়া হয়নি")
                continue
            if d.tool_mode == "fb" and d.mix_bgm and not has_fb_bgm:
                blocked_reasons.append("Facebook মিউজিক ফাইল দেওয়া হয়নি")
                continue
            if (
                d.tool_mode == "cut"
                and not d.cut_minutes
                and d.trim_start_sec <= 0.05
                and d.trim_end_sec <= 0.05
                and d.move_end_sec <= 0.05
            ):
                blocked_reasons.append("কাটিং বা ট্রিম সময় দেওয়া হয়নি")
                continue
            ready_drafts.append(d)

        if not ready_drafts:
            reason = blocked_reasons[0] if blocked_reasons else "প্রয়োজনীয় ফাইল বাকি আছে"
            await callback.answer(f"⛔ শুরু করা যায়নি: {reason}", show_alert=True)
            return

        awaiting_overlay.pop(user_id, None)
        awaiting_tk_overlay.pop(user_id, None)
        awaiting_bgm.pop(user_id, None)
        awaiting_yt_media.pop(user_id, None)

        started = 0
        for d in ready_drafts:
            k = (d.chat_id, d.menu_msg_id)
            drafts_by_msg.pop(k, None)
            if user_active_draft_key.get(user_id) == k:
                user_active_draft_key.pop(user_id, None)
            try:
                m_msg = callback.message if (msg_key == k) else await client.get_messages(d.chat_id, d.menu_msg_id)
            except Exception:
                m_msg = await client.send_message(d.chat_id, f"⏳ **{d.file_name}** প্রস্তুত হচ্ছে...")
            job_id = uuid.uuid4().hex[:8]
            asyncio.create_task(run_video_pipeline(client, m_msg, d, job_id=job_id))
            started += 1

        await callback.answer(f"🚀 একসাথে {started}টি ভিডিও এডিটিং শুরু হয়েছে!")


async def run_video_pipeline(
    client: Client,
    status_msg: Message,
    draft: JobDraft,
    job_id: Optional[str] = None,
) -> None:
    """
    সুপারফাস্ট ৩-ধাপের সমান্তরাল ভিডিও পাইপলাইন:
    - ডাউনলোড, এডিটিং ও আপলোডিং ৩টি স্বাধীন স্লটে একসাথে চলে।
    - একটি মাল্টি-পার্ট ভিডিওর পার্ট ১ আপলোড হতে হতেই পার্ট ২+ এডিটিং চলতে থাকে।
    - একাধিক ভিডিও পাঠালে সবগুলো একসাথে ডাউনলোড -> এডিট -> আপলোড পাইপলাইনে ঘোরে।
    """
    job_id = job_id or uuid.uuid4().hex[:8]
    cancel_event = asyncio.Event()
    active_jobs[job_id] = {
        "user_id": draft.user_id,
        "file_name": draft.file_name,
        "cancel_event": cancel_event,
    }
    job_cancel_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 এই ভিডিওটি বাতিল করুন", callback_data=f"cancel_job:{job_id}")]
    ])

    safe_ext = os.path.splitext(draft.file_name)[1] or ".mp4"
    download_path = os.path.join(config.DOWNLOAD_DIR, f"in_{job_id}{safe_ext}")
    loop = asyncio.get_running_loop()

    total_parts = 1
    uploaded_parts = 0
    stage_ui = {
        "dl_line": "",
        "edit_line": "",
        "up_line": "",
        "done_parts": 0,
    }
    ui_lock = asyncio.Lock()
    last_ui_ts = [0.0]

    async def refresh_status(force: bool = False) -> None:
        now = time.monotonic()
        txt: Optional[str] = None
        async with ui_lock:
            active_n = max(1, len(active_jobs))
            interval = max(config.PROGRESS_UPDATE_INTERVAL, active_n * 1.4)
            if not force and (now - last_ui_ts[0]) < interval:
                return
            last_ui_ts[0] = now

            hdr = (
                f"⚡ **সমান্তরাল স্টুডিও** "
                f"__(⬇️ {studio_stage_counts['dl']} | 🎬 {studio_stage_counts['edit']} | ⬆️ {studio_stage_counts['up']} একসাথে)__"
            )
            lines = [hdr, f"📁 **ফাইল:** `{draft.file_name}`"]
            if stage_ui["dl_line"]:
                lines.append(f"\n{stage_ui['dl_line']}")
            if stage_ui["edit_line"]:
                lines.append(f"\n{stage_ui['edit_line']}")
            if stage_ui["up_line"]:
                lines.append(f"\n{stage_ui['up_line']}")
            if total_parts > 1 and stage_ui["done_parts"] > 0:
                lines.append(f"\n✅ **আপলোড সম্পন্ন:** `{stage_ui['done_parts']}/{total_parts}` পার্ট")
            txt = "\n".join(lines)
        if txt:
            await safe_edit_message(status_msg, txt, reply_markup=job_cancel_kb)

    def schedule_refresh(force: bool = False) -> None:
        asyncio.run_coroutine_threadsafe(refresh_status(force=force), loop)

    part_upload_queue: asyncio.Queue[Optional[dict]] = asyncio.Queue(maxsize=2)

    async def _drain_upload_queue() -> None:
        while True:
            try:
                leftover = part_upload_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(leftover, dict):
                for tmp_f in (leftover.get("part_out"), leftover.get("part_thumb")):
                    if tmp_f and os.path.isfile(tmp_f):
                        try:
                            os.remove(tmp_f)
                        except OSError:
                            pass
            part_upload_queue.task_done()

    try:
        # ==========================================
        # ধাপ ১: স্বাধীন ডাউনলোড স্লট (অন্যান্য ভিডিও এডিট/আপলোডের সাথে সমান্তরাল)
        # ==========================================
        if download_semaphore.locked():
            stage_ui["dl_line"] = (
                f"⏳ **ডাউনলোড কিউতে অপেক্ষা করছে...** "
                f"(`{studio_stage_counts['dl']}/{config.MAX_CONCURRENT_DOWNLOADS} চালু`)"
            )
            await refresh_status(force=True)

        async with download_semaphore:
            if cancel_event.is_set():
                raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")
            studio_stage_counts["dl"] += 1
            try:
                video_msg = await client.get_messages(draft.chat_id, draft.video_msg_id)
                dl_start = time.monotonic()
                dl_last_emit = [0.0]

                def download_progress(current: int, total: int) -> None:
                    if cancel_event.is_set():
                        raise asyncio.CancelledError("ডাউনলোড বাতিল করা হয়েছে।")
                    now = time.monotonic()
                    interval = max(1.5, len(active_jobs) * 1.1)
                    if current < total and (now - dl_last_emit[0]) < interval:
                        return
                    dl_last_emit[0] = now

                    elapsed = max(0.1, now - dl_start)
                    speed_bps = current / elapsed
                    percent = (current / total * 100.0) if total > 0 else 0.0
                    eta = ((total - current) / speed_bps) if (total > 0 and speed_bps > 0) else -1.0

                    stage_ui["dl_line"] = (
                        f"⬇️ **ডাউনলোড হচ্ছে:** `[{make_progress_bar(percent)}]` **{percent:.1f}%**\n"
                        f"📦 `{format_bytes(current)} / {format_bytes(total)}` • ⚡ `{format_bytes(speed_bps)}/s` • ⏳ `{format_duration(eta)}`"
                    )
                    schedule_refresh(force=False)

                stage_ui["dl_line"] = "⬇️ **৪৮× সুপারফাস্ট ডাউনলোড শুরু হচ্ছে...**"
                await refresh_status(force=True)

                downloaded_file = await fast_download_video(
                    client,
                    video_msg,
                    dest_path=download_path,
                    progress=download_progress,
                    cancel_event=cancel_event,
                )
                if not downloaded_file or not os.path.isfile(downloaded_file):
                    raise RuntimeError("ভিডিও ফাইলটি ডাউনলোড করা যায়নি।")
                download_path = downloaded_file

                stage_ui["dl_line"] = "🔍 **ভিডিও পরীক্ষা করা হচ্ছে (ffprobe)...**"
                await refresh_status(force=True)
                v_info = await probe_video(download_path)
            finally:
                studio_stage_counts["dl"] = max(0, studio_stage_counts["dl"] - 1)
                stage_ui["dl_line"] = ""

        if cancel_event.is_set():
            raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")

        # ==========================================
        # ধাপ ২: পার্ট পরিকল্পনা (ডাউনলোড স্লট এখন অন্য ভিডিওর জন্য ফ্রি!)
        # ==========================================
        trim_st = max(0.0, float(draft.trim_start_sec or 0.0))
        trim_en = max(0.0, float(draft.trim_end_sec or 0.0))
        move_end = max(0.0, float(getattr(draft, "move_end_sec", 0.0) or 0.0))
        has_trim = (trim_st > 0.05) or (trim_en > 0.05)
        has_move_end = move_end > 0.05
        direct_cut_move_end = False

        if has_trim or has_move_end:
            eff_start_chk = trim_st
            eff_end_chk = max(0.0, float(v_info.duration) - trim_en)
            kept_chk = eff_end_chk - eff_start_chk
            if kept_chk < 1.0:
                raise RuntimeError(
                    f"ভিডিওর মোট দৈর্ঘ্য {format_duration(v_info.duration)} — "
                    f"শুরু থেকে {_format_trim_bn(trim_st)} ও শেষ থেকে {_format_trim_bn(trim_en)} "
                    "বাদ দিলে ভিডিওতে আর কিছু বাকি থাকে না!"
                )
            if has_move_end and move_end >= kept_chk - 0.5:
                raise RuntimeError(
                    f"শুরু ও শেষ বাদ দেওয়ার পর বাকি ভিডিওর দৈর্ঘ্য {format_duration(kept_chk)} — "
                    f"শেষ থেকে সামনে আনার সময় ({_format_trim_bn(move_end)}) তার চেয়ে কম হতে হবে!"
                )

        if has_move_end:
            if draft.tool_mode == "cut" and not draft.cut_minutes:
                direct_cut_move_end = True
            else:
                rearranged_path = os.path.join(config.DOWNLOAD_DIR, f"rearr_{job_id}.mp4")
                async with edit_semaphore:
                    if cancel_event.is_set():
                        raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")
                    studio_stage_counts["edit"] += 1
                    try:
                        stage_ui["edit_line"] = "🔁 **শুরু/শেষ কেটে ও শেষের অংশ সামনে আনা হচ্ছে...**"
                        await refresh_status(force=True)
                        await rearrange_trim_and_move_end(
                            input_path=download_path,
                            output_path=rearranged_path,
                            video_info=v_info,
                            trim_start_sec=trim_st,
                            trim_end_sec=trim_en,
                            move_end_sec=move_end,
                            fast_copy=(draft.tool_mode == "cut" and draft.cut_fast_copy),
                            cancel_event=cancel_event,
                        )
                    finally:
                        studio_stage_counts["edit"] = max(0, studio_stage_counts["edit"] - 1)
                        stage_ui["edit_line"] = ""
                if os.path.isfile(download_path) and download_path != rearranged_path:
                    try:
                        os.remove(download_path)
                    except OSError:
                        pass
                download_path = rearranged_path
                v_info = await probe_video(download_path)
                trim_st = 0.0
                trim_en = 0.0
                move_end = 0.0
                has_trim = False
                has_move_end = False

        if draft.tool_mode == "hl":
            segments: list[tuple[Optional[float], Optional[float]]] = [(None, None)]
        else:
            eff_start = trim_st if has_trim else 0.0
            eff_end = max(0.0, float(v_info.duration) - (trim_en if has_trim else 0.0))
            kept_dur = eff_end - eff_start
            if has_trim and kept_dur < 1.0:
                raise RuntimeError(
                    f"ভিডিওর মোট দৈর্ঘ্য {format_duration(v_info.duration)} — "
                    f"শুরু থেকে {_format_trim_bn(trim_st)} ও শেষ থেকে {_format_trim_bn(trim_en)} "
                    "বাদ দিলে ভিডিওতে আর কিছু বাকি থাকে না!"
                )

            if draft.tool_mode == "yt":
                segments = [(eff_start, kept_dur)] if has_trim else [(None, None)]
            else:
                split_mins = None
                if draft.tool_mode == "fb":
                    split_mins = draft.split_minutes
                elif draft.tool_mode == "tk":
                    split_mins = draft.tk_split_minutes
                elif draft.tool_mode == "cut":
                    split_mins = draft.cut_minutes

                if split_mins and split_mins > 0:
                    segments = []
                    seg_len = float(split_mins * 60)
                    if kept_dur <= seg_len + 5.0:
                        if draft.tool_mode == "cut" or has_trim:
                            segments.append((eff_start, kept_dur))
                        else:
                            segments.append((None, None))
                    else:
                        total_parts_est = math.ceil(kept_dur / seg_len)
                        for idx in range(total_parts_est):
                            start_s = eff_start + idx * seg_len
                            rem = eff_end - start_s
                            if rem < 3.0:
                                break
                            dur_s = min(seg_len, rem)
                            segments.append((start_s, dur_s))
                else:
                    if draft.tool_mode == "cut" or has_trim:
                        segments = [(eff_start, kept_dur)]
                    else:
                        segments = [(None, None)]

        total_parts = len(segments)

        # ==========================================
        # লাইভ স্ট্রিমিং মোড: সরাসরি RTMP পুশ (Facebook / YouTube / Both)
        # ==========================================
        if draft.tool_mode == "live":
            keys = load_live_keys(draft.user_id)
            targets = build_rtmp_targets(draft.live_platform, keys["fb"], keys["yt"])
            secrets_list = [k for k in (keys["fb"], keys["yt"]) if k]

            text_png_path: Optional[str] = None
            logo_to_use: Optional[str] = None
            try:
                if draft.live_use_text and draft.live_text.strip():
                    text_png_path = os.path.join(config.OUTPUT_DIR, f"livetxt_{job_id}.png")
                    render_floating_text_png(draft.live_text.strip(), text_png_path, font_size=38)
                if draft.live_use_logo:
                    cand_logo = get_live_logo_path(draft.user_id)
                    if os.path.isfile(cand_logo):
                        logo_to_use = cand_logo

                trim_end_arg = (eff_end if (has_trim and eff_end > eff_start) else None)
                live_cmd = build_live_ffmpeg_cmd(
                    video_path=download_path,
                    output_targets=targets,
                    quality=draft.live_quality,
                    loop=draft.live_loop,
                    text_png_path=text_png_path,
                    text_motion=draft.live_text_motion,
                    logo_path=logo_to_use,
                    trim_start=eff_start if has_trim else 0.0,
                    trim_end=trim_end_arg,
                    realtime=True,
                )

                stop_kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("⏹️ লাইভ বন্ধ করুন", callback_data=f"cancel_job:{job_id}")
                ]])

                plat_lbl = _live_platform_label(draft.live_platform)
                qual_lbl = _live_quality_label(draft.live_quality)
                mot_lbl = _live_motion_label(draft.live_text_motion) if text_png_path else "নেই"

                await safe_edit_message(
                    status_msg,
                    f"🔴 **লাইভ চালু হচ্ছে...**\n\n"
                    f"• ফাইল: `{draft.file_name}`\n"
                    f"• প্ল্যাটফর্ম: `{plat_lbl}`\n"
                    f"• কোয়ালিটি: `{qual_lbl}` | লুপ: `{'চালু' if draft.live_loop else 'একবার'}`\n"
                    f"• লেখা: `{mot_lbl}` | লোগো: `{'চালু' if logo_to_use else 'বন্ধ'}`\n\n"
                    "লাইভ বন্ধ করতে নিচের **⏹️ লাইভ বন্ধ করুন** বাটনে চাপুন।",
                    reply_markup=stop_kb,
                )

                async def _on_live_status(st: dict) -> None:
                    elapsed_s = float(st.get("elapsed", 0.0))
                    fps_s = str(st.get("fps", "0"))
                    spd_s = str(st.get("speed", "0x"))
                    br_s = str(st.get("bitrate", "0kbits/s"))
                    await safe_edit_message(
                        status_msg,
                        f"🔴 **লাইভ চলছে... (LIVE)**\n\n"
                        f"• ফাইল: `{draft.file_name}`\n"
                        f"• প্ল্যাটফর্ম: `{plat_lbl}`\n"
                        f"• সময়: `{format_duration(elapsed_s)}`\n"
                        f"• গতি: `{spd_s}` | FPS: `{fps_s}` | Bitrate: `{br_s}`\n"
                        f"• লেখা: `{mot_lbl}` | লোগো: `{'চালু' if logo_to_use else 'বন্ধ'}`\n\n"
                        "লাইভ বন্ধ করতে নিচের বাটন চাপুন 👇",
                        reply_markup=stop_kb,
                    )

                live_res = await run_live_stream(
                    cmd=live_cmd,
                    cancel_event=cancel_event,
                    secrets_to_redact=secrets_list,
                    on_status=_on_live_status,
                )
                elapsed_final = float(live_res.get("elapsed", 0.0))
                if live_res.get("stopped_by_user"):
                    await safe_edit_message(
                        status_msg,
                        f"⏹️ **লাইভ বন্ধ করা হয়েছে!**\n\n"
                        f"• প্ল্যাটফর্ম: `{plat_lbl}`\n"
                        f"• মোট লাইভ চলেছিল: `{format_duration(elapsed_final)}`"
                    )
                elif live_res.get("error"):
                    safe_err = redact_secrets(str(live_res["error"]), secrets_list)
                    await safe_edit_message(
                        status_msg,
                        f"❌ **লাইভ স্ট্রিম চালু/চলমান রাখতে সমস্যা হয়েছে:**\n`{safe_err[:300]}`\n\n"
                        "টিপস: আপনার Stream Key সঠিক ও সক্রিয় কিনা এবং Facebook/YouTube-এ Go Live প্রস্তুত কিনা চেক করুন।"
                    )
                else:
                    await safe_edit_message(
                        status_msg,
                        f"✅ **লাইভ স্ট্রিম সম্পন্ন হয়েছে!**\n\n"
                        f"• প্ল্যাটফর্ম: `{plat_lbl}`\n"
                        f"• মোট লাইভ সময়: `{format_duration(elapsed_final)}`"
                    )
            finally:
                if text_png_path and os.path.isfile(text_png_path):
                    try:
                        os.remove(text_png_path)
                    except OSError:
                        pass
            return

        # ==========================================
        # ধাপ ৩ ও ৪: প্রোডিউসার (এডিটিং) + কনজিউমার (আপলোডিং) একসাথে সমান্তরালভাবে
        # ==========================================
        async def _put_part_item(item: Optional[dict]) -> None:
            while True:
                if item is not None and cancel_event.is_set():
                    raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")
                if item is None and cancel_event.is_set():
                    return
                try:
                    await asyncio.wait_for(part_upload_queue.put(item), timeout=0.5)
                    return
                except asyncio.TimeoutError:
                    if cancel_event.is_set():
                        if item is None:
                            return
                        raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")

        async def _get_part_item() -> Optional[dict]:
            while True:
                if cancel_event.is_set() and part_upload_queue.empty():
                    return None
                try:
                    item = await asyncio.wait_for(part_upload_queue.get(), timeout=1.0)
                    part_upload_queue.task_done()
                    return item
                except asyncio.TimeoutError:
                    if cancel_event.is_set():
                        return None

        async def _edit_worker() -> None:
            nonlocal download_path
            highlight_segments: Optional[list[tuple[float, float]]] = None
            try:
                for part_idx, (start_s, dur_s) in enumerate(segments, start=1):
                    if cancel_event.is_set():
                        raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")

                    part_out = os.path.join(config.OUTPUT_DIR, f"out_{job_id}_p{part_idx}.mp4")
                    part_thumb = os.path.join(config.OUTPUT_DIR, f"thumb_{job_id}_p{part_idx}.jpg")

                    if draft.tool_mode == "yt":
                        title_lines = [draft.file_name]
                        title_preview = f"YouTube Copyright Edit — {draft.file_name}"
                    elif draft.tool_mode == "tk":
                        if draft.tk_use_text:
                            has_existing_date = bool(re.search(r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}", draft.tk_title_text))
                            date_part = _today_bd_date() if (draft.tk_show_date and not has_existing_date) else ""
                            if total_parts > 1:
                                sub_parts = [p for p in (date_part, f"পার্ট {to_bn_digits(part_idx)}") if p]
                                title_lines = [draft.tk_title_text, " ".join(sub_parts)]
                            elif date_part:
                                title_lines = [draft.tk_title_text, date_part]
                            else:
                                title_lines = [draft.tk_title_text]
                            title_preview = " ".join(title_lines)
                        else:
                            title_lines = []
                            title_preview = f"TikTok 9:16 — {draft.file_name} (পার্ট {to_bn_digits(part_idx)})" if total_parts > 1 else f"TikTok 9:16 — {draft.file_name}"
                    elif draft.tool_mode == "hl":
                        if draft.hl_style == "fb" and draft.hl_use_text:
                            title_lines = [draft.hl_title_text, f"{to_bn_digits(draft.hl_minutes)} মিনিট হাইলাইট"]
                            title_preview = " ".join(title_lines)
                        else:
                            title_lines = []
                            title_preview = f"Facebook হাইলাইট ({draft.hl_minutes} মি.) — {draft.file_name}"
                    elif draft.tool_mode == "cut":
                        title_lines = []
                        if total_parts == 1 and has_trim and not draft.cut_minutes:
                            title_preview = f"{draft.file_name} (ট্রিমড)"
                        else:
                            title_preview = f"{draft.file_name} — পার্ট {to_bn_digits(part_idx)}/{to_bn_digits(total_parts)}"
                    elif total_parts > 1:
                        title_lines = [draft.title_text, f"পার্ট ,{part_idx}"]
                        title_preview = " ".join(title_lines)
                    else:
                        title_lines = [draft.title_text]
                        title_preview = " ".join(title_lines)

                    if edit_semaphore.locked():
                        stage_ui["edit_line"] = (
                            f"⏳ **এডিটিং কিউতে (Part {part_idx}/{total_parts})...** "
                            f"(`{studio_stage_counts['edit']}/{config.MAX_CONCURRENT_EDITS} চালু`)"
                        )
                        await refresh_status(force=True)

                    ff_last_emit = [0.0]

                    async def on_ffmpeg_progress(
                        proc_sec: float,
                        total_sec: float,
                        percent: float,
                        fps_str: str,
                        speed_str: str,
                        eta_sec: float,
                    ) -> None:
                        now_ff = time.monotonic()
                        if percent < 99.5 and (now_ff - ff_last_emit[0]) < 1.5:
                            return
                        ff_last_emit[0] = now_ff

                        mode_hdr = {
                            "yt": "▶️ YouTube",
                            "tk": "🎵 TikTok",
                            "hl": "✨ হাইলাইট",
                            "cut": "✂️ কাটিং",
                        }.get(draft.tool_mode, "🎬 এডিটিং")
                        stage_ui["edit_line"] = (
                            f"🎬 **{mode_hdr} (Part {part_idx}/{total_parts}):** `[{make_progress_bar(percent)}]` **{percent:.1f}%**\n"
                            f"⏱️ `{format_duration(proc_sec)} / {format_duration(total_sec)}` • ⚡ `{speed_str}` (`{fps_str} fps`) • ⏳ `{format_duration(eta_sec)}`"
                        )
                        await refresh_status(force=False)

                    yt_bgm_path = None
                    cb_file = None
                    mv_file = None
                    tk_ov_file = None
                    hl_bgm_path = None
                    bgm_file_path = None

                    try:
                        async with edit_semaphore:
                            if cancel_event.is_set():
                                raise asyncio.CancelledError("কাজ বাতিল করা হয়েছে।")
                            studio_stage_counts["edit"] += 1
                            try:
                                stage_ui["edit_line"] = (
                                    f"🎬 **এডিটিং চলছে (Part {part_idx}/{total_parts})...** (`{title_preview}`)"
                                )
                                await refresh_status(force=True)

                                if draft.tool_mode == "hl" and highlight_segments is None:
                                    stage_ui["edit_line"] = (
                                        f"🧠 **সেরা মুহূর্ত খোঁজা হচ্ছে...** (`{draft.hl_minutes} মিনিটের হাইলাইট`)"
                                    )
                                    await refresh_status(force=True)
                                    highlight_segments = await analyze_highlight_segments(
                                        video_path=download_path,
                                        duration=v_info.duration,
                                        target_minutes=draft.hl_minutes,
                                        has_audio=v_info.has_audio,
                                        cancel_event=cancel_event,
                                    )

                                if draft.tool_mode == "yt":
                                    ibg_path, ibg_json = get_user_yt_ibg_paths(draft.user_id)
                                    ibg_layout = load_ibg_layout(ibg_json)
                                    if not ibg_layout:
                                        ibg_layout = await detect_ibg_layout(ibg_path)
                                        save_ibg_layout(ibg_layout, ibg_json)

                                    yt_bgm_path = get_user_yt_bgm_path(draft.user_id) if draft.yt_mix_bgm else None
                                    cb_p = get_user_yt_cb_path(draft.user_id)
                                    cb_file = cb_p if os.path.isfile(cb_p) else None
                                    mv_p = get_user_yt_myvid_path(draft.user_id)
                                    mv_file = mv_p if os.path.isfile(mv_p) else None

                                    out_w, out_h = await process_youtube_copyright_video(
                                        main_video_path=download_path,
                                        output_path=part_out,
                                        main_info=v_info,
                                        ibg_path=ibg_path,
                                        ibg_layout=ibg_layout,
                                        main_side=draft.yt_side,
                                        target_height=draft.yt_height,
                                        speed=draft.yt_speed,
                                        mirror=draft.yt_mirror,
                                        vocal_focus=draft.yt_vocal_focus,
                                        voice_mode=draft.yt_voice_mode,
                                        zoom_mode=draft.yt_zoom_mode,
                                        mcn_crop=draft.yt_mcn_crop,
                                        bgm_path=yt_bgm_path,
                                        bgm_volume=draft.yt_bgm_volume,
                                        cb_path=cb_file,
                                        cb_mode=draft.yt_cb_mode,
                                        myvid_path=mv_file,
                                        myvid_mode=draft.yt_myvid_mode,
                                        start_sec=start_s,
                                        segment_duration=dur_s,
                                        progress_callback=on_ffmpeg_progress,
                                        cancel_event=cancel_event,
                                    )
                                elif draft.tool_mode == "tk":
                                    tk_ov_p = get_user_tk_overlay_path(draft.user_id)
                                    tk_ov_file = tk_ov_p if (draft.tk_use_overlay and os.path.isfile(tk_ov_p)) else None
                                    tk_bgm_p = get_user_bgm_path(draft.user_id) if draft.tk_mix_bgm else None
                                    out_w, out_h = await process_tiktok_video(
                                        input_path=download_path,
                                        output_path=part_out,
                                        video_info=v_info,
                                        title_lines=title_lines,
                                        canvas_w=draft.tk_width,
                                        top_overlay_path=tk_ov_file,
                                        use_overlay=draft.tk_use_overlay,
                                        use_text=draft.tk_use_text,
                                        speed=draft.tk_speed,
                                        bgm_path=tk_bgm_p,
                                        bgm_volume=draft.tk_bgm_volume,
                                        mirror=draft.tk_mirror,
                                        vocal_focus=draft.tk_vocal_focus,
                                        voice_mode=draft.tk_voice_mode,
                                        zoom_mode=draft.tk_zoom_mode,
                                        start_sec=start_s,
                                        segment_duration=dur_s,
                                        progress_callback=on_ffmpeg_progress,
                                        cancel_event=cancel_event,
                                    )
                                    bgm_file_path = tk_bgm_p
                                elif draft.tool_mode == "hl":
                                    u_left_p = os.path.join(config.ASSETS_DIR, f"u_{draft.user_id}_left.png")
                                    u_right_p = os.path.join(config.ASSETS_DIR, f"u_{draft.user_id}_right.png")
                                    hl_left = u_left_p if os.path.isfile(u_left_p) else (config.LEFT_OVERLAY_PATH if os.path.isfile(config.LEFT_OVERLAY_PATH) else None)
                                    hl_right = u_right_p if os.path.isfile(u_right_p) else (config.RIGHT_OVERLAY_PATH if os.path.isfile(config.RIGHT_OVERLAY_PATH) else None)
                                    hl_bgm_path = get_user_bgm_path(draft.user_id) if draft.hl_mix_bgm else None
                                    out_w, out_h = await process_highlight_video(
                                        input_path=download_path,
                                        output_path=part_out,
                                        main_info=v_info,
                                        segments=highlight_segments or [(0.0, v_info.duration)],
                                        style=draft.hl_style,
                                        canvas_size=draft.hl_canvas_size,
                                        use_overlays=draft.hl_use_overlays,
                                        left_overlay_path=hl_left,
                                        right_overlay_path=hl_right,
                                        use_text=draft.hl_use_text,
                                        title_lines=title_lines,
                                        speed=draft.hl_speed,
                                        bgm_path=hl_bgm_path,
                                        bgm_volume=draft.hl_bgm_volume,
                                        mirror=draft.hl_mirror,
                                        vocal_focus=draft.hl_vocal_focus,
                                        voice_mode=draft.hl_voice_mode,
                                        zoom_mode=draft.hl_zoom_mode,
                                        progress_callback=on_ffmpeg_progress,
                                        cancel_event=cancel_event,
                                    )
                                elif draft.tool_mode == "cut":
                                    if direct_cut_move_end:
                                        out_w, out_h = await rearrange_trim_and_move_end(
                                            input_path=download_path,
                                            output_path=part_out,
                                            video_info=v_info,
                                            trim_start_sec=trim_st,
                                            trim_end_sec=trim_en,
                                            move_end_sec=move_end,
                                            fast_copy=draft.cut_fast_copy,
                                            progress_callback=on_ffmpeg_progress,
                                            cancel_event=cancel_event,
                                        )
                                    else:
                                        out_w, out_h = await split_video_cut_part(
                                            input_path=download_path,
                                            output_path=part_out,
                                            video_info=v_info,
                                            start_sec=start_s if start_s is not None else 0.0,
                                            segment_duration=dur_s if dur_s is not None else v_info.duration,
                                            fast_copy=draft.cut_fast_copy,
                                            progress_callback=on_ffmpeg_progress,
                                            cancel_event=cancel_event,
                                        )
                                else:
                                    left_ov_path, right_ov_path = get_user_overlay_paths(draft.user_id)
                                    bgm_file_path = get_user_bgm_path(draft.user_id) if draft.mix_bgm else None
                                    await process_video_part(
                                        input_path=download_path,
                                        output_path=part_out,
                                        video_info=v_info,
                                        title_lines=title_lines,
                                        speed=draft.speed,
                                        canvas_size=draft.canvas_size,
                                        left_overlay_path=left_ov_path,
                                        right_overlay_path=right_ov_path,
                                        bgm_path=bgm_file_path,
                                        bgm_volume=draft.bgm_volume,
                                        mirror=draft.mirror_video,
                                        vocal_focus=draft.vocal_focus,
                                        voice_mode=draft.voice_mode,
                                        zoom_mode=draft.zoom_mode,
                                        start_sec=start_s,
                                        segment_duration=dur_s,
                                        progress_callback=on_ffmpeg_progress,
                                        cancel_event=cancel_event,
                                    )
                                    out_w, out_h = draft.canvas_size, draft.canvas_size

                                out_info = await probe_video(part_out)
                                thumb_file = await generate_thumbnail(part_out, part_thumb)
                            finally:
                                studio_stage_counts["edit"] = max(0, studio_stage_counts["edit"] - 1)
                    except BaseException:
                        for temp_out in (part_out, part_thumb):
                            if os.path.isfile(temp_out):
                                try:
                                    os.remove(temp_out)
                                except OSError:
                                    pass
                        raise

                    if draft.tool_mode == "fb" and draft.title_text.strip() and draft.title_text.strip() != config.DEFAULT_TITLE:
                        raw_brand_title = draft.title_text.strip()
                    elif draft.tool_mode == "tk" and draft.tk_title_text.strip() and draft.tk_title_text.strip() != config.DEFAULT_TITLE:
                        raw_brand_title = draft.tk_title_text.strip()
                    elif draft.tool_mode == "hl" and draft.hl_title_text.strip() and draft.hl_title_text.strip() != config.DEFAULT_TITLE:
                        raw_brand_title = draft.hl_title_text.strip()
                    else:
                        raw_brand_title = draft.file_name

                    upload_file_name = _build_branded_filename(raw_brand_title, part_idx, total_parts)
                    caption_text = _build_stylish_caption(raw_brand_title, part_idx, total_parts)

                    # এডিটিং স্লট ফ্রি করে সরাসরি আপলোড কিউতে দেওয়া — এখনই পরের পার্টের এডিট চলবে!
                    if part_idx < total_parts:
                        stage_ui["edit_line"] = f"✅ Part {part_idx}/{total_parts} তৈরি -> পরের পার্ট শুরু হচ্ছে..."
                    else:
                        stage_ui["edit_line"] = ""

                    payload = {
                        "part_idx": part_idx,
                        "part_out": part_out,
                        "part_thumb": part_thumb,
                        "thumb_file": thumb_file,
                        "caption_text": caption_text,
                        "upload_file_name": upload_file_name,
                        "out_info": out_info,
                        "out_w": out_w,
                        "out_h": out_h,
                    }
                    try:
                        await _put_part_item(payload)
                    except BaseException:
                        for temp_out in (part_out, part_thumb):
                            if os.path.isfile(temp_out):
                                try:
                                    os.remove(temp_out)
                                except OSError:
                                    pass
                        raise
            except BaseException:
                cancel_event.set()
                raise
            finally:
                stage_ui["edit_line"] = ""
                # সব পার্ট এডিট শেষ হলেই মূল ডাউনলোড ফাইল মুছে ফেলা (আপলোড চলাকালীনও স্টোরেজ ফ্রি থাকবে)
                if download_path and os.path.isfile(download_path):
                    try:
                        os.remove(download_path)
                    except OSError:
                        pass
                await _put_part_item(None)
                await refresh_status(force=False)

        async def _upload_worker() -> None:
            nonlocal uploaded_parts
            try:
                while True:
                    item = await _get_part_item()
                    if item is None:
                        break
                    part_idx = item["part_idx"]
                    part_out = item["part_out"]
                    part_thumb = item["part_thumb"]
                    thumb_file = item["thumb_file"]
                    caption_text = item["caption_text"]
                    upload_file_name = item["upload_file_name"]
                    out_info = item["out_info"]
                    out_w = item["out_w"]
                    out_h = item["out_h"]

                    try:
                        if upload_semaphore.locked():
                            stage_ui["up_line"] = (
                                f"⏳ **আপলোড কিউতে (Part {part_idx}/{total_parts})...** "
                                f"(`{studio_stage_counts['up']}/{config.MAX_CONCURRENT_UPLOADS} চালু`)"
                            )
                            await refresh_status(force=True)

                        async with upload_semaphore:
                            if cancel_event.is_set():
                                raise asyncio.CancelledError("আপলোড বাতিল করা হয়েছে।")
                            studio_stage_counts["up"] += 1
                            try:
                                up_start = time.monotonic()
                                up_last_emit = [0.0]

                                def upload_progress(current: int, total: int) -> None:
                                    if cancel_event.is_set():
                                        raise asyncio.CancelledError("আপলোড বাতিল করা হয়েছে।")
                                    now = time.monotonic()
                                    if current < total and (now - up_last_emit[0]) < max(1.5, len(active_jobs) * 1.1):
                                        return
                                    up_last_emit[0] = now

                                    elapsed = max(0.1, now - up_start)
                                    speed_bps = current / elapsed
                                    percent = (current / total * 100.0) if total > 0 else 0.0
                                    eta = ((total - current) / speed_bps) if (total > 0 and speed_bps > 0) else -1.0

                                    stage_ui["up_line"] = (
                                        f"⬆️ **আপলোড (Part {part_idx}/{total_parts}):** `[{make_progress_bar(percent)}]` **{percent:.1f}%**\n"
                                        f"📦 `{format_bytes(current)} / {format_bytes(total)}` • ⚡ `{format_bytes(speed_bps)}/s` • ⏳ `{format_duration(eta)}`"
                                    )
                                    schedule_refresh(force=False)

                                stage_ui["up_line"] = f"⬆️ **৪৮× সুপারফাস্ট আপলোড শুরু হচ্ছে (Part {part_idx}/{total_parts})...**"
                                await refresh_status(force=True)

                                await client.send_video(
                                    chat_id=draft.chat_id,
                                    video=part_out,
                                    caption=caption_text,
                                    file_name=upload_file_name,
                                    duration=int(round(out_info.duration)),
                                    width=out_w,
                                    height=out_h,
                                    thumb=thumb_file,
                                    supports_streaming=True,
                                    progress=upload_progress,
                                )
                                uploaded_parts += 1
                                stage_ui["done_parts"] = uploaded_parts
                            finally:
                                studio_stage_counts["up"] = max(0, studio_stage_counts["up"] - 1)
                                stage_ui["up_line"] = ""
                    finally:
                        for temp_out in (part_out, part_thumb):
                            if os.path.isfile(temp_out):
                                try:
                                    os.remove(temp_out)
                                except OSError:
                                    pass
                        await refresh_status(force=False)
            except BaseException:
                cancel_event.set()
                await _drain_upload_queue()
                raise

        await asyncio.gather(_edit_worker(), _upload_worker())

        done_speed = {
            "yt": draft.yt_speed,
            "tk": draft.tk_speed,
            "hl": draft.hl_speed,
            "cut": 1.0,
            "live": 1.0,
        }.get(draft.tool_mode, draft.speed)
        done_tool_name = {
            "yt": "YouTube Copyright Tool",
            "tk": "TikTok 9:16 Tool",
            "hl": "Facebook স্মার্ট হাইলাইট টুল",
            "cut": "ভিডিও কাটিং টুল",
            "live": "লাইভ স্ট্রিমিং স্টুডিও",
        }.get(draft.tool_mode, "Facebook Tool")
        await safe_edit_message(
            status_msg,
            f"✅ **সম্পন্ন হয়েছে!** (`{draft.file_name}`)\n\n"
            f"• টুল: `{done_tool_name}`\n"
            f"• মোট আপলোড করা পার্ট: `{uploaded_parts}/{total_parts}`\n"
            f"• স্পিড: `{done_speed:.2f}x`\n"
            f"• স্টোরেজ পরিষ্কার রাখতে সব অস্থায়ী ফাইল মুছে ফেলা হয়েছে।"
        )

    except asyncio.CancelledError:
        await safe_edit_message(status_msg, f"🛑 **কাজটি বাতিল করা হয়েছে (`{draft.file_name}`) এবং অস্থায়ী ফাইল মুছে ফেলা হয়েছে।**")
    except Exception as exc:
        await safe_edit_message(status_msg, f"❌ **একটি সমস্যা হয়েছে (`{draft.file_name}`):**\n`{exc}`")
    finally:
        active_jobs.pop(job_id, None)
        await _drain_upload_queue()
        if download_path and os.path.isfile(download_path):
            try:
                os.remove(download_path)
            except OSError:
                pass


if __name__ == "__main__":
    print("🤖 টেলিগ্রাম ভিডিও এডিটিং বট চালু হচ্ছে...")
    app.run()
