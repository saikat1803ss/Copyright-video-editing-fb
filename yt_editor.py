import asyncio
import json
import math
import os
import re
import time
from dataclasses import asdict, dataclass
from typing import Awaitable, Callable, Optional

import config
from editor import (
    VideoInfo,
    build_mixed_audio_filters,
    build_zoom_video_filters,
    probe_audio,
    probe_video,
)


@dataclass
class IbgLayout:
    """ডুয়াল-ফ্রেম IBG ভিডিওর ফ্রেম মাপ ও বিভাজন স্থানাঙ্ক"""
    width: int
    height: int
    duration: float
    fps: float
    x_left: int
    x_split: int
    x_right: int
    y_top: int
    y_bottom: int

    def get_frame_rect(self, side: str, out_w: int, out_h: int) -> tuple[int, int, int, int]:
        """
        আউটপুট রেজোলিউশন (out_w x out_h) অনুযায়ী বাম অথবা ডান ফ্রেমের
        সঠিক স্থানাঙ্ক (x, y, w, h) বের করে (সমান জোড় সংখ্যা ও মাঝের দাগে ১-২ পিক্সেল নিরাপদ ওভারল্যাপসহ)।
        """
        sx = out_w / max(1, self.width)
        sy = out_h / max(1, self.height)

        fy = int(round(self.y_top * sy))
        fy_bot = int(round(self.y_bottom * sy))
        fy = max(0, min(out_h - 4, fy))
        fy_bot = max(fy + 4, min(out_h, fy_bot))
        fh = max(4, (fy_bot - fy) // 2 * 2)

        fx_left = max(0, int(round(self.x_left * sx)))
        fx_split = max(fx_left + 4, min(out_w - 4, int(round(self.x_split * sx))))
        fx_right = min(out_w, max(fx_split + 4, int(round(self.x_right * sx))))

        if side == "right":
            fx = fx_split
            fw = max(4, (fx_right - fx_split) // 2 * 2)
        else:
            fx = fx_left
            # ১-২ পিক্সেল অতিরিক্ত নিয়ে জোড় করা যাতে মাঝের অংশে IBG-এর পুরোনো ছবির কোনো দাগ না দেখা যায়
            raw_w = min(out_w - fx_left, (fx_split - fx_left) + 2)
            fw = max(4, raw_w // 2 * 2)

        # ফ্রেম ক্যানভাসের বাইরে না যায়
        if fx + fw > out_w:
            fw = max(4, (out_w - fx) // 2 * 2)
        if fy + fh > out_h:
            fh = max(4, (out_h - fy) // 2 * 2)
        return fx, fy, fw, fh


def save_ibg_layout(layout: IbgLayout, json_path: str) -> None:
    """ডিটেক্ট করা IBG লেআউট JSON ফাইলে সংরক্ষণ করে"""
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(asdict(layout), f, ensure_ascii=False, indent=2)


def load_ibg_layout(json_path: str) -> Optional[IbgLayout]:
    """আগে সংরক্ষণ করা IBG লেআউট JSON থেকে লোড করে"""
    if not os.path.isfile(json_path):
        return None
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return IbgLayout(
            width=int(data["width"]),
            height=int(data["height"]),
            duration=float(data["duration"]),
            fps=float(data["fps"]),
            x_left=int(data["x_left"]),
            x_split=int(data["x_split"]),
            x_right=int(data["x_right"]),
            y_top=int(data["y_top"]),
            y_bottom=int(data["y_bottom"]),
        )
    except Exception:
        return None


async def _extract_rgb_frame(video_path: str, ts_sec: float, w: int, h: int) -> Optional[bytes]:
    """নির্দিষ্ট সময়ের একটি RGB24 ফ্রেম মেমোরিতে বের করে"""
    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{max(0.0, ts_sec):.3f}",
        "-i", video_path,
        "-vframes", "1",
        "-vf", f"scale={w}:{h}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await proc.communicate()
    expected = w * h * 3
    if proc.returncode == 0 and len(stdout) == expected:
        return stdout
    return None


async def detect_ibg_layout(ibg_path: str) -> IbgLayout:
    """
    যেকোনো কাস্টমাইজ করা ডুয়াল-ফ্রেম IBG ভিডিও বিশ্লেষণ করে স্বয়ংক্রিয়ভাবে
    উপরের বার (y_top), নিচের বার (y_bottom) এবং মাঝের বাম/ডান বিভাজন (x_split) খুঁজে বের করে।
    একাধিক ফ্রেমের গড় এজ স্ট্রেংথ ব্যবহার করায় চলমান দৃশ্যে ভুল হয় না।
    """
    info = await probe_video(ibg_path)
    w, h = info.width, info.height
    dur = max(1.0, info.duration or 5.0)

    # ফ্রেম বিশ্লেষণের জন্য স্যাম্পল সাইজ (বড় ভিডিওতে দ্রুত কাজ করার জন্য)
    sw = min(w, 854)
    sh = max(60, int(round(h * (sw / max(1, w)))))

    timestamps = [dur * r for r in (0.12, 0.35, 0.60, 0.82) if dur * r < dur - 0.1]
    if not timestamps:
        timestamps = [0.0]

    frames: list[bytes] = []
    for ts in timestamps:
        raw = await _extract_rgb_frame(ibg_path, ts, sw, sh)
        if raw:
            frames.append(raw)

    if not frames:
        # নিরাপদ ডিফল্ট (স্ট্যান্ডার্ড ডুয়াল-ফ্রেম IBG অনুপাত)
        return IbgLayout(
            width=w, height=h, duration=dur, fps=info.fps,
            x_left=0, x_split=w // 2, x_right=w,
            y_top=int(round(h * 0.20)), y_bottom=int(round(h * 0.86)),
        )

    nf = len(frames)
    x_margin = max(10, int(sw * 0.05))
    span_x = max(1, sw - 2 * x_margin)

    # প্রতিটি সারিতে গড় ভার্টিক্যাল এজ জাম্প হিসাব
    row_jumps = [0.0] * (sh - 1)
    for y in range(sh - 1):
        acc = 0
        row_off1 = y * sw * 3
        row_off2 = (y + 1) * sw * 3
        for raw in frames:
            for x in range(x_margin, sw - x_margin):
                o1 = row_off1 + x * 3
                o2 = row_off2 + x * 3
                acc += abs(raw[o1] - raw[o2]) + abs(raw[o1 + 1] - raw[o2 + 1]) + abs(raw[o1 + 2] - raw[o2 + 2])
        row_jumps[y] = acc / (nf * span_x)

    # উপরের ও নিচের বারের সীমা খোঁজা
    top_lo, top_hi = int(sh * 0.05), int(sh * 0.42)
    top_slice = row_jumps[top_lo:top_hi]
    y_top_s = 0
    if top_slice:
        top_med = sorted(top_slice)[len(top_slice) // 2]
        top_peak = max(top_slice)
        if top_peak > max(38.0, top_med * 2.5):
            y_top_s = top_lo + top_slice.index(top_peak) + 1

    bot_lo, bot_hi = int(sh * 0.58), min(sh - 2, int(sh * 0.96))
    bot_slice = row_jumps[bot_lo:bot_hi]
    y_bot_s = sh
    if bot_slice:
        bot_med = sorted(bot_slice)[len(bot_slice) // 2]
        bot_peak = max(bot_slice)
        if bot_peak > max(38.0, bot_med * 2.5):
            y_bot_s = bot_lo + bot_slice.index(bot_peak) + 1

    if y_bot_s - y_top_s < int(sh * 0.32):
        y_top_s = int(sh * 0.20)
        y_bot_s = int(sh * 0.86)

    # মাঝের ডুয়াল-ফ্রেম অঞ্চলের বাম-ডান বিভাজন (x_split) খোঁজা
    mid_y1 = min(sh - 2, y_top_s + max(4, int((y_bot_s - y_top_s) * 0.08)))
    mid_y2 = max(mid_y1 + 4, y_bot_s - max(4, int((y_bot_s - y_top_s) * 0.08)))
    span_y = max(1, mid_y2 - mid_y1)

    col_diffs = [0.0] * (sw - 1)
    x_search_lo = int(sw * 0.28)
    x_search_hi = min(sw - 2, int(sw * 0.72))
    for x in range(x_search_lo, x_search_hi):
        acc = 0
        for raw in frames:
            for y in range(mid_y1, mid_y2):
                o1 = (y * sw + x) * 3
                o2 = o1 + 3
                acc += abs(raw[o1] - raw[o2]) + abs(raw[o1 + 1] - raw[o2 + 1]) + abs(raw[o1 + 2] - raw[o2 + 2])
        col_diffs[x] = acc / (nf * span_y)

    mid_slice = col_diffs[x_search_lo:x_search_hi]
    x_split_s = sw // 2
    if mid_slice:
        mid_med = sorted(mid_slice)[len(mid_slice) // 2]
        mid_peak = max(mid_slice)
        if mid_peak > max(35.0, mid_med * 2.1):
            x_split_s = x_search_lo + mid_slice.index(mid_peak) + 1

    # মূল রেজোলিউশনে রূপান্তর
    rx = w / sw
    ry = h / sh
    return IbgLayout(
        width=w,
        height=h,
        duration=dur,
        fps=info.fps,
        x_left=0,
        x_split=max(8, min(w - 8, int(round(x_split_s * rx)))),
        x_right=w,
        y_top=max(0, min(h - 16, int(round(y_top_s * ry)))),
        y_bottom=max(16, min(h, int(round(y_bot_s * ry)))),
    )


def compute_yt_output_size(ibg_w: int, ibg_h: int, target_height: int) -> tuple[int, int]:
    """IBG অনুপাত ঠিক রেখে আউটপুট রেজোলিউশন (জোড় পিক্সেলে) নির্ধারণ করে"""
    if target_height <= 0:
        return max(16, ibg_w // 2 * 2), max(16, ibg_h // 2 * 2)
    out_h = max(16, target_height // 2 * 2)
    out_w = max(16, int(round(ibg_w * (out_h / max(1, ibg_h)))) // 2 * 2)
    return out_w, out_h


def _yt_bitrate_for_height(out_h: int) -> tuple[str, str]:
    if out_h <= 540:
        return config.YT_MAXRATE_480, config.YT_BUFSIZE_480
    if out_h <= 720:
        return config.YT_MAXRATE_720, config.YT_BUFSIZE_720
    return config.YT_MAXRATE_1080, config.YT_BUFSIZE_1080


async def _get_or_build_ibg_cache(
    ibg_path: str,
    out_w: int,
    out_h: int,
    out_fps: int,
) -> tuple[str, bool]:
    """
    IBG ভিডিওকে নির্দিষ্ট (out_w x out_h @ out_fps)-এ একবার আগে থেকে ক্যাশ করে রাখে
    যাতে প্রতি ফ্রেমে IBG রিসাইজ করতে না হয় (ভিডিও এডিট ৩০-৪০% দ্রুত করে)।
    """
    cache_path = f"{ibg_path}.cache_{out_w}x{out_h}_{out_fps}fps.mp4"
    try:
        src_mtime = os.path.getmtime(ibg_path)
        if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 1024 and os.path.getmtime(cache_path) >= src_mtime:
            return cache_path, True
    except OSError:
        pass

    tmp_cache = f"{cache_path}.tmp_{int(time.time() * 1000)}.mp4"
    cmd = [
        "ffmpeg", "-y", "-threads", "0", "-i", ibg_path,
        "-vf", f"fps={out_fps},scale={out_w}:{out_h}:flags=fast_bilinear,setsar=1,format=yuv420p",
        "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
        tmp_cache,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        await proc.communicate()
        if proc.returncode == 0 and os.path.isfile(tmp_cache) and os.path.getsize(tmp_cache) > 1024:
            os.replace(tmp_cache, cache_path)
            return cache_path, True
    except Exception:
        pass
    finally:
        if os.path.isfile(tmp_cache):
            try:
                os.remove(tmp_cache)
            except OSError:
                pass
    return ibg_path, False


async def _prepare_normalized_clip(
    src_path: str,
    dest_path: str,
    out_w: int,
    out_h: int,
    out_fps: int,
    cancel_event: Optional[asyncio.Event] = None,
) -> None:
    """
    ঐচ্ছিক Intro / Outro ক্লিপ (Country Blocker বা My Video)-কে মূল আউটপুটের
    সঠিক রেজোলিউশন, FPS ও ৪৮kHz স্টেরিও AAC অডিওতে রূপান্তর করে যাতে -c copy কনক্যাট নিখুঁত হয়।
    """
    info = await probe_video(src_path)
    maxrate, bufsize = _yt_bitrate_for_height(out_h)

    cmd = ["ffmpeg", "-y", "-threads", "0", "-filter_threads", "0", "-filter_complex_threads", "0", "-i", src_path]
    if not info.has_audio:
        cmd.extend(["-f", "lavfi", "-t", f"{max(0.5, info.duration):.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])

    v_filter = (
        f"[0:v]fps={out_fps},scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=fast_bilinear,"
        f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p[v]"
    )
    if info.has_audio:
        a_filter = "[0:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a]"
    else:
        a_filter = "[1:a]aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo[a]"

    cmd.extend([
        "-filter_complex", f"{v_filter};{a_filter}",
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", config.FFMPEG_PRESET, "-crf", config.FFMPEG_CRF,
        "-maxrate", maxrate, "-bufsize", bufsize,
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2",
        "-shortest",
        dest_path,
    ])
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    while proc.returncode is None:
        if cancel_event and cancel_event.is_set():
            proc.kill()
            raise asyncio.CancelledError("প্রসেসিং বাতিল করা হয়েছে।")
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            continue
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="ignore")[-800:]
        raise RuntimeError(f"অতিরিক্ত ক্লিপ প্রসেসিং ব্যর্থ হয়েছে:\n{err}")


async def _encode_yt_main_slice(
    main_video_path: str,
    dest_path: str,
    main_info: VideoInfo,
    ibg_path: str,
    ibg_is_cached: bool,
    out_w: int,
    out_h: int,
    out_fps: int,
    fx: int,
    fy: int,
    fw: int,
    fh: int,
    fx2: int,
    fy2: int,
    fw2: int,
    fh2: int,
    speed: float,
    mirror: bool,
    vocal_focus: bool,
    voice_mode: str,
    zoom_mode: str,
    mcn_crop: bool,
    bgm_path: Optional[str],
    bgm_volume: float,
    frame2_source: Optional[str],
    overlay_source: Optional[str],
    needs_audio_for_concat: bool,
    slice_start_sec: float,
    slice_dur_sec: float,
    total_expected_out_dur: float,
    completed_out_before: float,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]],
    cancel_event: Optional[asyncio.Event],
) -> None:
    """মূল ভিডিওর একটি অংশ (বা পুরো ভিডিও) IBG ফ্রেমে বসিয়ে এবং লুপড BGM মিশিয়ে সুপারফাস্ট এনকোড করে"""
    maxrate, bufsize = _yt_bitrate_for_height(out_h)
    expected_slice_out = max(0.5, slice_dur_sec / max(speed, 0.1))

    cmd = ["ffmpeg", "-y", "-threads", "0", "-filter_threads", "0", "-filter_complex_threads", "0"]
    if slice_start_sec > 0.01:
        cmd.extend(["-ss", f"{slice_start_sec:.3f}"])
    cmd.extend(["-t", f"{slice_dur_sec:.3f}", "-i", main_video_path])

    # ইনপুট ১: লুপ করা (প্রি-ক্যাশড) IBG ভিডিও
    cmd.extend(["-stream_loop", "-1", "-i", ibg_path])
    next_idx = 2

    # ব্যাকগ্রাউন্ড মিউজিক ইনপুট (ছোট হলে বিরতিহীন PCM aloop, বড় হলে stream_loop)
    bgm_idx: Optional[int] = None
    bgm_use_aloop = False
    bgm_loop_samples = 28800000
    if bgm_path and os.path.isfile(bgm_path):
        bgm_idx = next_idx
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
        next_idx += 1

    # অপর ফ্রেমের ঐচ্ছিক ভিডিও
    frame2_idx: Optional[int] = None
    if frame2_source:
        frame2_idx = next_idx
        cmd.extend(["-stream_loop", "-1", "-i", frame2_source])
        next_idx += 1

    # হালকা কপিরাইট-ব্লকার ওভারলে ভিডিও
    ov_idx: Optional[int] = None
    if overlay_source:
        ov_idx = next_idx
        cmd.extend(["-stream_loop", "-1", "-i", overlay_source])
        next_idx += 1

    filters: list[str] = []
    if ibg_is_cached:
        # ক্যাশড IBG আগে থেকেই সঠিক সাইজ, FPS এবং yuv420p-তে আছে — সরাসরি ওভারলে ইনপুটে নেওয়া
        ibg_label = "1:v"
    else:
        filters.append(
            f"[1:v]fps={out_fps},scale={out_w}:{out_h}:flags=fast_bilinear,setsar=1,format=yuv420p[ibg_v]"
        )
        ibg_label = "ibg_v"

    main_v_steps: list[str] = []
    if abs(speed - 1.0) >= 0.001:
        main_v_steps.append(f"setpts=PTS/{speed:.4f}")
    main_v_steps.append(f"fps={out_fps}")
    eff_w, eff_h = main_info.width, main_info.height
    if mcn_crop and main_info.width >= 64 and main_info.height >= 64:
        div = float(config.YT_MCN_CROP_DIVISOR)
        main_v_steps.append(
            f"crop=trunc(iw/{div:.2f}/2)*2:trunc(ih/{div:.2f}/2)*2:(iw-ow)/2:(ih-oh)/2"
        )
        eff_w = max(32, int(main_info.width / div) // 2 * 2)
        eff_h = max(32, int(main_info.height / div) // 2 * 2)
    # আগে অনুপাত অনুযায়ী সেন্টার ক্রপ এবং পরে প্রি-স্কেল + জুম-ইন/জুম-আউট করলে পিক্সেল প্রসেসিং কমে ও ছবি ঝকঝকে থাকে
    main_v_steps.append(
        f"crop=trunc(min(iw\\,ih*{fw}/{fh})/2)*2:trunc(min(ih\\,iw*{fh}/{fw})/2)*2:(iw-ow)/2:(ih-oh)/2"
    )
    cropped_src_w = min(eff_w, int(round(eff_h * fw / max(1, fh))))
    cropped_src_h = min(eff_h, int(round(eff_w * fh / max(1, fw))))
    main_v_steps.extend(
        build_zoom_video_filters(
            src_w=cropped_src_w,
            src_h=cropped_src_h,
            target_w=fw,
            target_h=fh,
            out_fps=out_fps,
            zoom_mode=zoom_mode,
        )
    )
    if mirror:
        main_v_steps.append("hflip")
    main_v_steps.extend(["setsar=1", "format=yuv420p"])
    filters.append(f"[0:v]{','.join(main_v_steps)}[main_v]")

    filters.append(f"[{ibg_label}][main_v]overlay=x={fx}:y={fy}:shortest=1:eval=init:format=yuv420[vstage1]")
    current_v = "vstage1"

    if frame2_idx is not None:
        filters.append(
            f"[{frame2_idx}:v]fps={out_fps},"
            f"crop=trunc(min(iw\\,ih*{fw2}/{fh2})/2)*2:trunc(min(ih\\,iw*{fh2}/{fw2})/2)*2:(iw-ow)/2:(ih-oh)/2,"
            f"scale={fw2}:{fh2}:flags=fast_bilinear,setsar=1,format=yuv420p[f2_v]"
        )
        filters.append(f"[{current_v}][f2_v]overlay=x={fx2}:y={fy2}:shortest=1:eval=init:format=yuv420[vstage2]")
        current_v = "vstage2"

    if ov_idx is not None:
        filters.append(
            f"[{ov_idx}:v]fps={out_fps},"
            f"crop=trunc(min(iw\\,ih*{fw}/{fh})/2)*2:trunc(min(ih\\,iw*{fh}/{fw})/2)*2:(iw-ow)/2:(ih-oh)/2,"
            f"scale={fw}:{fh}:flags=fast_bilinear,setsar=1,format=yuva420p,colorchannelmixer=aa=0.14[cb_ov]"
        )
        filters.append(f"[{current_v}][cb_ov]overlay=x={fx}:y={fy}:shortest=1:eval=init:format=yuv420[vstage3]")
        current_v = "vstage3"

    audio_map_args = build_mixed_audio_filters(
        filters=filters,
        has_main_audio=main_info.has_audio,
        speed=speed,
        vocal_focus=vocal_focus,
        voice_mode=voice_mode,
        bgm_idx=bgm_idx,
        bgm_use_aloop=bgm_use_aloop,
        bgm_loop_samples=bgm_loop_samples,
        bgm_volume=bgm_volume,
        expected_out_dur=expected_slice_out,
        needs_audio_for_concat=needs_audio_for_concat,
    )

    cmd.extend([
        "-filter_complex", ";".join(filters),
        "-map", f"[{current_v}]",
        *audio_map_args,
        "-c:v", "libx264",
        "-preset", config.FFMPEG_PRESET,
        "-crf", config.FFMPEG_CRF,
        "-g", "60",
        "-x264-params", "rc-lookahead=0:sync-lookahead=0",
        "-threads", "0",
        "-maxrate", maxrate,
        "-bufsize", bufsize,
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        dest_path,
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

    out_time_sec = 0.0
    fps_str = "0"
    speed_str = "0.0x"
    last_cb_time = 0.0
    start_wall_time = time.monotonic()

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
                cur_total_done = completed_out_before + (expected_slice_out if is_end else out_time_sec)
                percent = min(100.0, (cur_total_done / max(0.5, total_expected_out_dur)) * 100.0)

                eta_sec = -1.0
                speed_match = re.search(r"([\d.]+)", speed_str)
                if speed_match:
                    sp_val = float(speed_match.group(1))
                    if sp_val > 0.01:
                        eta_sec = max(0.0, (total_expected_out_dur - cur_total_done) / sp_val)
                elif out_time_sec > 1.0:
                    elapsed = now - start_wall_time
                    rate = out_time_sec / max(elapsed, 0.1)
                    eta_sec = max(0.0, (total_expected_out_dur - cur_total_done) / max(rate, 0.01))

                if progress_callback:
                    await progress_callback(
                        min(cur_total_done, total_expected_out_dur),
                        total_expected_out_dur,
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


def _resolve_mid_cut_offset(mode: str, base_dur: float) -> Optional[float]:
    """মধ্যবর্তী অবস্থানের জন্য মূল ভিডিওর সঠিক সেকেন্ড অফসেট বের করে"""
    if mode == "middle":
        return max(0.5, base_dur * 0.50)
    if mode == "before_2m":
        # ভিডিও ২ মিনিটের বেশি লম্বা হলে ঠিক শেষের ২ মিনিট আগে; ছোট হলে শেষের ২৫% আগে
        if base_dur > 130.0:
            return max(1.0, base_dur - 120.0)
        return max(0.5, base_dur * 0.75)
    return None


async def process_youtube_copyright_video(
    main_video_path: str,
    output_path: str,
    main_info: VideoInfo,
    ibg_path: str,
    ibg_layout: IbgLayout,
    main_side: str = "left",
    target_height: int = config.YT_DEFAULT_HEIGHT,
    speed: float = config.YT_DEFAULT_SPEED,
    mirror: bool = False,
    vocal_focus: bool = True,
    voice_mode: str = config.YT_DEFAULT_VOICE_MODE,
    zoom_mode: str = config.DEFAULT_ZOOM_MODE,
    mcn_crop: bool = config.YT_DEFAULT_MCN_CROP,
    bgm_path: Optional[str] = None,
    bgm_volume: float = config.YT_DEFAULT_BGM_VOLUME,
    cb_path: Optional[str] = None,
    cb_mode: str = "middle",
    myvid_path: Optional[str] = None,
    myvid_mode: str = "end",
    start_sec: Optional[float] = None,
    segment_duration: Optional[float] = None,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> tuple[int, int]:
    """
    YouTube Copyright Tool এর মূল ভিডিও প্রসেসিং ইঞ্জিন:
    ১. ডুয়াল-ফ্রেম IBG ভিডিও লুপ করে মূল ভিডিওর পুরো সময় জুড়ে বসায়
    ২. মূল ভিডিওকে নির্ধারিত বাম/ডান ফ্রেমের মাপে ক্রপ ও স্কেল করে (যাতে কোনো ফাঁকা অংশ না থাকে)
    ৩. মূল অডিওর সাথে কপিরাইট-ফ্রি ব্যাকগ্রাউন্ড মিউজিক বারবার রিপিট করে মিক্স করে
    ৪. ঐচ্ছিক Country Blocker Video ও My Video (মাঝখানে / শেষের ২ মিনিট আগে / একদম লাস্টে / শুরুতে / অপর ফ্রেমে / হালকা ওভারলে) যুক্ত করে
    ৫. লাইভ প্রোগ্রেস আপডেট দেয় এবং শেষে সব টেম্প ফাইল পরিষ্কার করে
    রিটার্ন করে: (output_width, output_height)
    """
    out_w, out_h = compute_yt_output_size(ibg_layout.width, ibg_layout.height, target_height)
    out_fps = min(config.YT_OUTPUT_FPS, max(24, int(round(main_info.fps or 24.0))))
    fx, fy, fw, fh = ibg_layout.get_frame_rect(main_side, out_w, out_h)
    opp_side = "right" if main_side == "left" else "left"
    fx2, fy2, fw2, fh2 = ibg_layout.get_frame_rect(opp_side, out_w, out_h)

    # IBG ভিডিও একবার প্রি-ক্যাশ করে রাখা যাতে পুরো এডিটের সময় রি-স্কেল করতে না হয়
    cached_ibg_path, ibg_is_cached = await _get_or_build_ibg_cache(ibg_path, out_w, out_h, out_fps)

    base_start = float(start_sec) if (start_sec is not None and start_sec > 0) else 0.0
    if segment_duration is not None and segment_duration > 0:
        base_dur = float(segment_duration)
    else:
        base_dur = max(1.0, float(main_info.duration) - base_start)
    total_expected_out_dur = max(1.0, base_dur / max(speed, 0.1))

    intro_sources: list[str] = []
    end_sources: list[str] = []
    mid_insertions: list[tuple[float, str]] = []  # (offset_in_base_dur, src_path)
    frame2_source: Optional[str] = None
    overlay_source: Optional[str] = None

    for src, mode in ((cb_path, cb_mode), (myvid_path, myvid_mode)):
        if not src or not os.path.isfile(src):
            continue
        if mode == "intro":
            intro_sources.append(src)
        elif mode in {"end", "outro"}:
            end_sources.append(src)
        elif mode in {"middle", "before_2m"}:
            off = _resolve_mid_cut_offset(mode, base_dur)
            if off is not None and 0.5 < off < base_dur - 0.5:
                mid_insertions.append((off, src))
            else:
                end_sources.append(src)
        elif mode == "frame2":
            if frame2_source is None:
                frame2_source = src
        elif mode == "overlay":
            if overlay_source is None:
                overlay_source = src

    # মধ্যবর্তী কাট পয়েন্টগুলো ক্রম অনুযায়ী সাজানো এবং ১ সেকেন্ডের কম কাছাকাছি পয়েন্ট একত্র করা
    mid_insertions.sort(key=lambda item: item[0])
    cut_groups: list[tuple[float, list[str]]] = []
    for off, src in mid_insertions:
        if cut_groups and abs(off - cut_groups[-1][0]) < 1.0:
            cut_groups[-1][1].append(src)
        else:
            cut_groups.append((off, [src]))

    # মূল ভিডিওর স্লাইস তৈরি [(rel_start, rel_dur), ...]
    main_slices: list[tuple[float, float]] = []
    prev_off = 0.0
    for cut_off, _ in cut_groups:
        if cut_off - prev_off >= 0.5:
            main_slices.append((prev_off, cut_off - prev_off))
            prev_off = cut_off
    if base_dur - prev_off >= 0.3:
        main_slices.append((prev_off, base_dur - prev_off))
    elif not main_slices:
        main_slices.append((0.0, base_dur))

    needs_concat = bool(intro_sources or end_sources or len(main_slices) > 1 or cut_groups)
    temp_files: list[str] = []

    try:
        # প্রতিটি মূল স্লাইস এনকোড করা
        encoded_main_slices: list[str] = []
        completed_out_so_far = 0.0
        for s_idx, (rel_start, rel_dur) in enumerate(main_slices):
            slice_out = output_path if not needs_concat else f"{output_path}.slice_{s_idx}.mp4"
            if needs_concat:
                temp_files.append(slice_out)

            await _encode_yt_main_slice(
                main_video_path=main_video_path,
                dest_path=slice_out,
                main_info=main_info,
                ibg_path=cached_ibg_path,
                ibg_is_cached=ibg_is_cached,
                out_w=out_w,
                out_h=out_h,
                out_fps=out_fps,
                fx=fx, fy=fy, fw=fw, fh=fh,
                fx2=fx2, fy2=fy2, fw2=fw2, fh2=fh2,
                speed=speed,
                mirror=mirror,
                vocal_focus=vocal_focus,
                voice_mode=voice_mode,
                zoom_mode=zoom_mode,
                mcn_crop=mcn_crop,
                bgm_path=bgm_path,
                bgm_volume=bgm_volume,
                frame2_source=frame2_source,
                overlay_source=overlay_source,
                needs_audio_for_concat=needs_concat,
                slice_start_sec=base_start + rel_start,
                slice_dur_sec=rel_dur,
                total_expected_out_dur=total_expected_out_dur,
                completed_out_before=completed_out_so_far,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            encoded_main_slices.append(slice_out)
            completed_out_so_far += rel_dur / max(speed, 0.1)

        # প্রয়োজনে Intro, মধ্যবর্তী Country Blocker/My Video এবং End ক্লিপগুলো কনক্যাট করা
        if needs_concat:
            concat_parts: list[str] = []
            norm_cache: dict[str, str] = {}

            async def _get_norm_clip(src_file: str, tag: str) -> str:
                if src_file in norm_cache:
                    return norm_cache[src_file]
                c_path = f"{output_path}.clip_{tag}.mp4"
                temp_files.append(c_path)
                await _prepare_normalized_clip(src_file, c_path, out_w, out_h, out_fps, cancel_event)
                norm_cache[src_file] = c_path
                return c_path

            for idx, src in enumerate(intro_sources):
                concat_parts.append(await _get_norm_clip(src, f"intro_{idx}"))

            for s_idx, slice_file in enumerate(encoded_main_slices):
                concat_parts.append(slice_file)
                if s_idx < len(cut_groups):
                    _, group_srcs = cut_groups[s_idx]
                    for g_idx, g_src in enumerate(group_srcs):
                        concat_parts.append(await _get_norm_clip(g_src, f"mid_{s_idx}_{g_idx}"))

            # কোনো cut_group বাকি থাকলে (যেমন শেষ প্রান্তে) শেষে যুক্ত করা
            for g_rem_idx in range(len(encoded_main_slices), len(cut_groups)):
                _, group_srcs = cut_groups[g_rem_idx]
                for g_idx, g_src in enumerate(group_srcs):
                    concat_parts.append(await _get_norm_clip(g_src, f"tail_{g_rem_idx}_{g_idx}"))

            for idx, src in enumerate(end_sources):
                concat_parts.append(await _get_norm_clip(src, f"end_{idx}"))

            list_file = f"{output_path}.concat.txt"
            temp_files.append(list_file)
            with open(list_file, "w", encoding="utf-8") as lf:
                for p in concat_parts:
                    safe_p = os.path.abspath(p).replace("'", "'\\''")
                    lf.write(f"file '{safe_p}'\n")

            c_proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", list_file, "-c", "copy", "-movflags", "+faststart", output_path,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, c_err = await c_proc.communicate()
            if c_proc.returncode != 0:
                raise RuntimeError(f"ক্লিপ কনক্যাট ব্যর্থ হয়েছে:\n{c_err.decode('utf-8', errors='ignore')[-600:]}")

        return out_w, out_h

    finally:
        for tf in temp_files:
            if os.path.isfile(tf):
                try:
                    os.remove(tf)
                except OSError:
                    pass
