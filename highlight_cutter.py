import array
import asyncio
import json
import math
import os
from typing import Awaitable, Callable, Optional

from PIL import features

import config
from editor import (
    VideoInfo,
    build_mixed_audio_filters,
    build_zoom_video_filters,
    compute_video_geometry,
    probe_audio,
    probe_video,
    render_composite_overlay_png,
    run_ffmpeg_with_progress,
)


def _zscore_normalize(values: list[float]) -> list[float]:
    if not values:
        return []
    n = len(values)
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / n
    std = math.sqrt(var)
    if std < 1e-6:
        return [0.0] * n
    return [(x - mean) / std for x in values]


def _smooth_series(values: list[float], radius: int = 2) -> list[float]:
    n = len(values)
    if n == 0 or radius <= 0:
        return values
    out = [0.0] * n
    for i in range(n):
        lo = max(0, i - radius)
        hi = min(n, i + radius + 1)
        out[i] = sum(values[lo:hi]) / (hi - lo)
    return out


async def _extract_audio_1s_energy(
    video_path: str,
    total_bins: int,
    cancel_event: Optional[asyncio.Event] = None,
) -> list[float]:
    """৪kHz মনো স্যাম্পল থেকে প্রতি ১ সেকেন্ডের অডিও এনার্জি (RMS) দ্রুত বের করে"""
    sr = 4000
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", video_path,
        "-vn", "-ac", "1", "-ar", str(sr),
        "-f", "s16le", "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60.0)
    except asyncio.TimeoutError:
        proc.kill()
        return [0.0] * total_bins

    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError("বাতিল করা হয়েছে।")

    if not stdout or proc.returncode != 0:
        return [0.0] * total_bins

    usable_len = len(stdout) - (len(stdout) % 2)
    samples = array.array("h")
    samples.frombytes(stdout[:usable_len])

    bins = [0.0] * total_bins
    for sec in range(total_bins):
        s_idx = sec * sr
        e_idx = min(len(samples), s_idx + sr)
        if s_idx >= len(samples):
            break
        # স্পিডের জন্য প্রতি ৪র্থ স্যাম্পল ব্যবহার (১০০০ স্যাম্পল/সেকেন্ড)
        chunk = samples[s_idx:e_idx:4]
        if chunk:
            acc = 0.0
            for val in chunk:
                acc += val * val
            bins[sec] = math.sqrt(acc / len(chunk))
    return bins


async def _extract_visual_1s_motion(
    video_path: str,
    total_bins: int,
    cancel_event: Optional[asyncio.Event] = None,
) -> list[float]:
    """১fps ৪৮x২৭ গ্রেস্কেল ফ্রেম থেকে প্রতি সেকেন্ডের ভিজ্যুয়াল অ্যাকশন ও সিন-চেঞ্জ বের করে"""
    fw, fh = 48, 27
    frame_bytes = fw * fh
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", video_path,
        "-an",
        "-vf", f"fps=1,scale={fw}:{fh}:flags=fast_bilinear,format=gray",
        "-f", "rawvideo", "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60.0)
    except asyncio.TimeoutError:
        proc.kill()
        return [0.0] * total_bins

    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError("বাতিল করা হয়েছে।")

    if not stdout or proc.returncode != 0:
        return [0.0] * total_bins

    bins = [0.0] * total_bins
    n_frames = min(total_bins, len(stdout) // frame_bytes)
    prev: Optional[bytes] = None
    for idx in range(n_frames):
        off = idx * frame_bytes
        cur = stdout[off : off + frame_bytes]
        if prev is not None:
            diff = sum(abs(a - b) for a, b in zip(cur, prev))
            bins[idx] = diff / frame_bytes
        prev = cur
    return bins


async def analyze_highlight_segments(
    video_path: str,
    duration: float,
    target_minutes: int,
    has_audio: bool = True,
    cancel_event: Optional[asyncio.Event] = None,
) -> list[tuple[float, float]]:
    """
    ভিডিওর পুরো টাইমলাইন বিশ্লেষণ করে সবচেয়ে ইন্টারেস্টিং, অ্যাকশনপূর্ণ ও আকর্ষণীয় মুহূর্তগুলো
    ধারাবাহিক (chronological) অর্ডারে বেছে নেয় যাতে মোট দৈর্ঘ্য target_minutes মিনিট হয়।
    """
    safe_dur = max(1.0, float(duration))
    target_sec = max(15.0, float(target_minutes * 60))

    if safe_dur <= target_sec + 5.0:
        return [(0.0, safe_dur)]

    total_bins = max(1, int(math.floor(safe_dur)))

    try:
        if has_audio:
            rms_bins, motion_bins = await asyncio.gather(
                _extract_audio_1s_energy(video_path, total_bins, cancel_event),
                _extract_visual_1s_motion(video_path, total_bins, cancel_event),
            )
        else:
            rms_bins = [0.0] * total_bins
            motion_bins = await _extract_visual_1s_motion(video_path, total_bins, cancel_event)
    except asyncio.CancelledError:
        raise
    except Exception:
        rms_bins = [0.0] * total_bins
        motion_bins = [0.0] * total_bins

    audio_delta = [0.0] * total_bins
    for i in range(1, total_bins):
        audio_delta[i] = abs(rms_bins[i] - rms_bins[i - 1])

    z_rms = _zscore_normalize(rms_bins)
    z_delta = _zscore_normalize(audio_delta)
    z_motion = _zscore_normalize(motion_bins)

    if any(abs(x) > 0.01 for x in z_rms):
        raw_scores = [
            0.50 * z_rms[i] + 0.30 * z_delta[i] + 0.20 * z_motion[i]
            for i in range(total_bins)
        ]
    else:
        raw_scores = z_motion[:] if any(abs(x) > 0.01 for x in z_motion) else [1.0] * total_bins

    scores = _smooth_series(raw_scores, radius=2)

    # বড় ভিডিওর শুরু ও শেষের ৪% ক্রেডিট/টাইটেল কার্ড এড়ানো
    trim_edge = int(total_bins * 0.04) if safe_dur > 120.0 else 0
    usable_start = min(trim_edge, max(0, total_bins - int(target_sec)))
    usable_end = max(usable_start + int(target_sec), total_bins - trim_edge)
    usable_span = max(1, usable_end - usable_start)

    num_clips = max(3, min(8, int(round(target_sec / 42.0))))
    if usable_span < num_clips * 10:
        num_clips = max(1, min(num_clips, usable_span // 8))

    base_clip_dur = target_sec / num_clips
    section_len = usable_span / num_clips

    chosen: list[tuple[float, float]] = []
    min_gap = 2.0

    for idx in range(num_clips):
        sec_lo = usable_start + int(math.floor(idx * section_len))
        sec_hi = usable_start + int(math.ceil((idx + 1) * section_len))
        sec_hi = min(total_bins, max(sec_lo + 1, sec_hi))

        clip_len = min(base_clip_dur, float(sec_hi - sec_lo))
        win_bins = max(1, int(round(clip_len)))

        best_start = sec_lo
        best_score = -1e18

        max_cand_start = max(sec_lo, sec_hi - win_bins)
        # ইনফো/আউটফো খুব বেশি গায়ে না লাগে সেজন্য আগের ক্লিপের পর একটু ফাঁকা রাখা
        if chosen:
            prev_end = chosen[-1][0] + chosen[-1][1]
            sec_lo_safe = max(sec_lo, int(math.ceil(prev_end + min_gap)))
            if sec_lo_safe <= max_cand_start:
                sec_lo = sec_lo_safe

        prefix = [0.0] * (total_bins + 1)
        for j in range(total_bins):
            prefix[j + 1] = prefix[j] + scores[j]

        for cand in range(sec_lo, max_cand_start + 1):
            c_end = min(total_bins, cand + win_bins)
            avg_sc = (prefix[c_end] - prefix[cand]) / max(1, c_end - cand)
            if avg_sc > best_score:
                best_score = avg_sc
                best_start = cand

        chosen.append((float(best_start), float(clip_len)))

    # ওভারল্যাপ থাকলে মার্জ করা এবং মোট দৈর্ঘ্য target_sec-এর কাছাকাছি রাখা
    merged: list[list[float]] = []
    for st, ln in chosen:
        st = max(0.0, min(st, safe_dur - 1.0))
        ln = max(1.0, min(ln, safe_dur - st))
        if merged and st <= merged[-1][0] + merged[-1][1] + 1.0:
            new_end = max(merged[-1][0] + merged[-1][1], st + ln)
            merged[-1][1] = new_end - merged[-1][0]
        else:
            merged.append([st, ln])

    total_sel = sum(item[1] for item in merged)
    if total_sel > target_sec + 1.0:
        excess = total_sel - target_sec
        for item in reversed(merged):
            if excess <= 0:
                break
            take = min(excess, max(0.0, item[1] - 5.0))
            item[1] -= take
            excess -= take
    elif total_sel < target_sec - 2.0 and merged:
        deficit = target_sec - total_sel
        for idx, item in enumerate(merged):
            if deficit <= 0:
                break
            next_limit = merged[idx + 1][0] - 1.0 if idx + 1 < len(merged) else safe_dur
            avail_room = max(0.0, next_limit - (item[0] + item[1]))
            add = min(deficit, avail_room)
            item[1] += add
            deficit -= add

    return [(round(st, 3), round(ln, 3)) for st, ln in merged if ln >= 1.5]


async def process_highlight_video(
    input_path: str,
    output_path: str,
    main_info: VideoInfo,
    segments: list[tuple[float, float]],
    style: str = "fb",  # "fb" = 1:1 Facebook মোড, "raw" = আসল অ্যাসপেক্ট রেশিও
    canvas_size: int = config.CANVAS_SIZE,
    use_overlays: bool = True,
    left_overlay_path: Optional[str] = None,
    right_overlay_path: Optional[str] = None,
    use_text: bool = True,
    title_lines: Optional[list[str]] = None,
    speed: float = config.DEFAULT_SPEED,
    bgm_path: Optional[str] = None,
    bgm_volume: float = config.DEFAULT_BGM_VOLUME,
    mirror: bool = False,
    vocal_focus: bool = True,
    voice_mode: str = config.DEFAULT_VOICE_MODE,
    zoom_mode: str = config.DEFAULT_ZOOM_MODE,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> tuple[int, int]:
    """
    নির্বাচিত হাইলাইট অংশগুলো জোড়া লাগিয়ে সম্পূর্ণ Facebook (বা মূল রেশিও) ভিডিও তৈরি করে।
    সব ওভারলে ও লেখা সম্পূর্ণ ঐচ্ছিক (না দিলেও বা বন্ধ রাখলেও কাজ করবে)।
    """
    if not segments:
        segments = [(0.0, main_info.duration)]

    canvas = canvas_size or config.CANVAS_SIZE
    src_w = main_info.width if main_info.width > 0 else 1280
    src_h = main_info.height if main_info.height > 0 else 720

    if style == "fb":
        scaled_w, scaled_h, top_bar_h = compute_video_geometry(src_w, src_h, canvas)
        out_w, out_h = canvas, canvas
    else:
        scale_factor = min(1.0, canvas / max(src_w, src_h)) if max(src_w, src_h) > canvas else 1.0
        scaled_w = max(2, (int(round(src_w * scale_factor)) // 2) * 2)
        scaled_h = max(2, (int(round(src_h * scale_factor)) // 2) * 2)
        top_bar_h = 0
        out_w, out_h = scaled_w, scaled_h

    if canvas <= 540 and main_info.fps > 25.0:
        target_fps = 24
    elif main_info.fps > config.MAX_OUTPUT_FPS + 0.5:
        target_fps = config.MAX_OUTPUT_FPS
    else:
        target_fps = max(15, min(config.MAX_OUTPUT_FPS, int(round(main_info.fps or 24.0))))

    overlay_png_path = f"{output_path}.hl_ov.png"
    has_overlay_png = False
    clean_lines = [ln.strip() for ln in (title_lines or []) if ln and ln.strip()]

    if style == "fb" and (use_overlays or (use_text and clean_lines)):
        has_overlay_png = render_composite_overlay_png(
            title_lines=clean_lines if use_text else [],
            output_png=overlay_png_path,
            top_bar_height=max(top_bar_h, int(round(120 * (canvas / 1080.0)))),
            left_overlay_path=left_overlay_path if use_overlays else None,
            right_overlay_path=right_overlay_path if use_overlays else None,
            canvas_size=canvas,
            font_path=config.FONT_PATH,
        )

    cmd = ["ffmpeg", "-y", "-threads", "0", "-filter_threads", "0", "-filter_complex_threads", "0"]

    num_clips = len(segments)
    for st, dur in segments:
        if st > 0.05:
            cmd.extend(["-ss", f"{st:.3f}"])
        cmd.extend(["-t", f"{dur:.3f}", "-i", input_path])

    next_idx = num_clips
    overlay_idx: Optional[int] = None
    if has_overlay_png and os.path.isfile(overlay_png_path):
        overlay_idx = next_idx
        cmd.extend(["-i", overlay_png_path])
        next_idx += 1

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

    filters: list[str] = []
    # প্রতিটি ক্লিপের জন্য একরকম সাইজ/FPS নিশ্চিত করে concat করা
    concat_v_w = max(2, (int(round(scaled_w * 1.16)) // 2) * 2) if zoom_mode != "off" else scaled_w
    concat_v_h = max(2, (int(round(scaled_h * 1.16)) // 2) * 2) if zoom_mode != "off" else scaled_h
    fmt_a = "aresample=48000,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"

    if num_clips == 1:
        filters.append(f"[0:v]setpts=PTS-STARTPTS[vcat]")
        if main_info.has_audio:
            filters.append(f"[0:a]asetpts=PTS-STARTPTS,{fmt_a}[acat]")
    else:
        concat_pads = []
        for idx in range(num_clips):
            filters.append(
                f"[{idx}:v]setpts=PTS-STARTPTS,fps={target_fps},"
                f"scale={concat_v_w}:{concat_v_h}:flags=fast_bilinear,setsar=1,format=yuv420p[vc{idx}]"
            )
            concat_pads.append(f"[vc{idx}]")
            if main_info.has_audio:
                filters.append(f"[{idx}:a]asetpts=PTS-STARTPTS,{fmt_a}[ac{idx}]")
                concat_pads.append(f"[ac{idx}]")

        if main_info.has_audio:
            filters.append(f"{''.join(concat_pads)}concat=n={num_clips}:v=1:a=1[vcat][acat]")
        else:
            filters.append(f"{''.join(concat_pads)}concat=n={num_clips}:v=1:a=0[vcat]")

    v_chain: list[str] = []
    if abs(speed - 1.0) >= 0.001:
        v_chain.append(f"setpts=PTS/{speed:.4f}")
    v_chain.append(f"fps={target_fps}")
    v_chain.extend(
        build_zoom_video_filters(
            src_w=concat_v_w,
            src_h=concat_v_h,
            target_w=scaled_w,
            target_h=scaled_h,
            out_fps=target_fps,
            zoom_mode=zoom_mode,
        )
    )
    if mirror:
        v_chain.append("hflip")
    if style == "fb":
        v_chain.append(f"pad={canvas}:{canvas}:(ow-iw)/2:(oh-ih)/2:color=black")
    v_chain.append("setsar=1")
    v_chain.append("format=yuv420p")
    filters.append(f"[vcat]{','.join(v_chain)}[vbase]")

    current_v = "vbase"
    if overlay_idx is not None:
        filters.append(f"[{current_v}][{overlay_idx}:v]overlay=x=0:y=0:eval=init:format=yuv420[vout]")
        current_v = "vout"

    if style == "fb" and use_text and not features.check("raqm") and clean_lines and os.path.isfile(config.FONT_PATH):
        txt_file = f"{output_path}.hl.txt"
        with open(txt_file, "w", encoding="utf-8") as tf:
            tf.write("\n".join(clean_lines))
        safe_font = config.FONT_PATH.replace("\\", "/").replace(":", "\\:")
        safe_txt = txt_file.replace("\\", "/").replace(":", "\\:")
        y_pos = max(10, (top_bar_h - 45) // 2)
        filters.append(
            f"[{current_v}]drawtext=fontfile='{safe_font}':textfile='{safe_txt}':"
            f"fontcolor=white:fontsize={int(36 * (canvas / 1080.0))}:x=(w-text_w)/2:y={y_pos}[vtxt]"
        )
        current_v = "vtxt"

    raw_total_dur = sum(dur for _, dur in segments)
    expected_out_dur = max(1.0, raw_total_dur / max(speed, 0.1))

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
        expected_out_dur=expected_out_dur,
        needs_audio_for_concat=False,
        main_audio_label="acat",
    )
    if audio_map_args and not main_info.has_audio and bgm_idx is not None and "-shortest" not in audio_map_args:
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

    try:
        await run_ffmpeg_with_progress(
            cmd=cmd,
            expected_out_dur=expected_out_dur,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )
    finally:
        for temp_f in (overlay_png_path, f"{output_path}.hl.txt"):
            if os.path.isfile(temp_f):
                try:
                    os.remove(temp_f)
                except OSError:
                    pass

    return out_w, out_h


async def _probe_cut_metadata(input_path: str, start_sec: float) -> tuple[dict, list[float]]:
    """কাটিংয়ের আগে ভিডিও স্ট্রিম তথ্য ও start_sec এর পরের কী-ফ্রেম টাইমস্ট্যাম্প দ্রুত খুঁজে বের করে"""
    cmd_meta = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_streams", input_path,
    ]
    cmd_kfs = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-read_intervals", f"{max(0.0, start_sec - 0.1):.2f}%+10",
        "-show_entries", "packet=pts_time,flags",
        "-of", "csv=p=0",
        input_path,
    ]

    p_meta = await asyncio.create_subprocess_exec(
        *cmd_meta, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    p_kfs = await asyncio.create_subprocess_exec(
        *cmd_kfs, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    (meta_out, _), (kfs_out, _) = await asyncio.gather(p_meta.communicate(), p_kfs.communicate())

    meta: dict = {}
    if p_meta.returncode == 0:
        try:
            streams = json.loads(meta_out.decode("utf-8", errors="ignore")).get("streams", [])
            vs = next((s for s in streams if s.get("codec_type") == "video"), None)
            aus = next((s for s in streams if s.get("codec_type") == "audio"), None)
            if vs:
                tb_str = str(vs.get("time_base", "1/15360"))
                tb_den = 15360
                if "/" in tb_str:
                    try:
                        cand_den = int(tb_str.split("/", 1)[1])
                        if 100 <= cand_den <= 1000000:
                            tb_den = cand_den
                    except ValueError:
                        pass
                meta = {
                    "v_codec": str(vs.get("codec_name", "")).lower(),
                    "v_profile": str(vs.get("profile", "")).lower(),
                    "pix_fmt": str(vs.get("pix_fmt", "yuv420p")) or "yuv420p",
                    "tb_den": tb_den,
                    "r_frame_rate": str(vs.get("r_frame_rate", "")),
                    "has_audio": aus is not None,
                    "a_codec": str(aus.get("codec_name", "")).lower() if aus else "",
                    "a_channels": int(aus.get("channels", 2) or 2) if aus else 2,
                    "a_rate": int(aus.get("sample_rate", 48000) or 48000) if aus else 48000,
                }
        except Exception:
            meta = {}

    kfs: list[float] = []
    if p_kfs.returncode == 0:
        for line in kfs_out.decode("utf-8", errors="ignore").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and "K" in parts[1]:
                try:
                    t = float(parts[0])
                    if t >= max(0.0, start_sec - 0.05):
                        kfs.append(t)
                except ValueError:
                    continue
        kfs.sort()

    return meta, kfs


async def _quick_duration(file_path: str) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", file_path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        return 0.0
    try:
        return float(out.decode("utf-8", errors="ignore").strip() or "0")
    except ValueError:
        return 0.0


async def split_video_cut_part(
    input_path: str,
    output_path: str,
    video_info: VideoInfo,
    start_sec: float,
    segment_duration: float,
    fast_copy: bool = True,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> tuple[int, int]:
    """
    সুপারফাস্ট ডেডিকেটেড ভিডিও কাটিং টুল (টার্গেট <= ১–৫ সেকেন্ড):
    - fast_copy=True হলে আল্ট্রা-ফাস্ট স্ট্রিম কপি (-c copy) ও দরকার হলে শুধু শুরুর ১টি GOP স্লাইভারে স্মার্ট বাউন্ডারি-কাট করে
    - fast_copy=False হলে সম্পূর্ণ ফ্রেম-অ্যাকুরেট রি-এনকোড করে
    """
    safe_start = max(0.0, float(start_sec or 0.0))
    expected_out_dur = max(0.5, float(segment_duration or 1.0))
    out_w = video_info.width if video_info.width > 0 else 1280
    out_h = video_info.height if video_info.height > 0 else 720

    if fast_copy:
        # ধাপ ক: শুরু কাটতে না হলে (start <= 0.1s) সরাসরি পিওর স্ট্রিম-কপি (~০.৫-১.৫ সে.)
        if safe_start <= 0.1:
            cmd_copy = [
                "ffmpeg", "-y", "-threads", "0",
                "-i", input_path,
                "-t", f"{expected_out_dur:.3f}",
                "-map", "0:v:0",
                "-map", "0:a?",
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                "-nostats",
                output_path,
            ]
            try:
                await run_ffmpeg_with_progress(
                    cmd=cmd_copy,
                    expected_out_dur=expected_out_dur,
                    progress_callback=progress_callback,
                    cancel_event=cancel_event,
                )
                if os.path.isfile(output_path) and os.path.getsize(output_path) > 1024:
                    return out_w, out_h
            except asyncio.CancelledError:
                raise
            except Exception:
                if os.path.isfile(output_path):
                    try:
                        os.remove(output_path)
                    except OSError:
                        pass
        else:
            # ধাপ খ: শুরু > ০ হলে ১-৫ সেকেন্ডের ভেতর নির্ভুল কাটিং (স্মার্ট বাউন্ডারি-কাট / ডাইরেক্ট কপি)
            meta, kfs = await _probe_cut_metadata(input_path, safe_start)
            next_kf = kfs[0] if kfs else None
            gap = (next_kf - safe_start) if next_kf is not None else 999.0

            # যদি খুব কাছাকাছি (<= ০.৬ সে.) কী-ফ্রেম থাকে তবে সরাসরি সেই কী-ফ্রেম থেকে কপি (~০.৫ সে.)
            direct_seek = safe_start
            direct_dur = expected_out_dur
            if next_kf is not None and 0.0 <= gap <= 0.6 and (expected_out_dur - gap) >= 0.8:
                direct_seek = next_kf
                direct_dur = expected_out_dur - gap

            # যদি H.264/AAC হয় ও কী-ফ্রেমের গ্যাপ ০.৬–৭.০ সে. হয়: শুধু শুরুর ছোট অংশ এনকোড + বাকি কপি (~১–২.৫ সে.)
            smart_tried = False
            if (
                meta.get("v_codec") == "h264"
                and (not meta.get("has_audio") or meta.get("a_codec") in {"aac", "mp3", ""})
                and next_kf is not None
                and 0.6 < gap <= 7.0
                and (expected_out_dur - gap) >= 1.0
            ):
                smart_tried = True
                p1 = f"{output_path}.sc1.mp4"
                p2 = f"{output_path}.sc2.mp4"
                lst = f"{output_path}.sclist.txt"
                try:
                    head_dur = gap
                    tail_dur = max(0.5, expected_out_dur - head_dur)
                    cmd_p1 = [
                        "ffmpeg", "-y", "-v", "error", "-threads", "0",
                        "-ss", f"{safe_start:.3f}",
                        "-i", input_path,
                        "-t", f"{head_dur:.6f}",
                        "-map", "0:v:0",
                    ]
                    if meta.get("has_audio"):
                        cmd_p1.extend(["-map", "0:a:0?"])
                    cmd_p1.extend([
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-bf", "0",
                        "-video_track_timescale", str(meta.get("tb_den", 15360)),
                        "-pix_fmt", meta.get("pix_fmt", "yuv420p"),
                    ])
                    prof = meta.get("v_profile", "")
                    if "high" in prof:
                        cmd_p1.extend(["-profile:v", "high"])
                    elif "main" in prof:
                        cmd_p1.extend(["-profile:v", "main"])
                    if meta.get("has_audio"):
                        cmd_p1.extend([
                            "-c:a", "aac", "-b:a", "128k",
                            "-ac", str(max(1, min(2, meta.get("a_channels", 2)))),
                            "-ar", str(meta.get("a_rate", 48000)),
                        ])
                    cmd_p1.append(p1)

                    cmd_p2 = [
                        "ffmpeg", "-y", "-v", "error", "-threads", "0",
                        "-ss", f"{next_kf:.6f}", "-noaccurate_seek",
                        "-i", input_path,
                        "-t", f"{tail_dur:.6f}",
                        "-map", "0:v:0",
                        "-map", "0:a:0?" if meta.get("has_audio") else "-an",
                        "-c", "copy",
                        "-avoid_negative_ts", "make_zero",
                        p2,
                    ]
                    if not meta.get("has_audio"):
                        cmd_p2 = [
                            "ffmpeg", "-y", "-v", "error", "-threads", "0",
                            "-ss", f"{next_kf:.6f}", "-noaccurate_seek",
                            "-i", input_path,
                            "-t", f"{tail_dur:.6f}",
                            "-map", "0:v:0", "-an",
                            "-c:v", "copy",
                            "-avoid_negative_ts", "make_zero",
                            p2,
                        ]

                    proc1 = await asyncio.create_subprocess_exec(
                        *cmd_p1, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                    )
                    proc2 = await asyncio.create_subprocess_exec(
                        *cmd_p2, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                    )
                    await asyncio.gather(proc1.communicate(), proc2.communicate())

                    if (
                        proc1.returncode == 0
                        and proc2.returncode == 0
                        and os.path.isfile(p1)
                        and os.path.isfile(p2)
                        and os.path.getsize(p1) > 512
                        and os.path.getsize(p2) > 512
                    ):
                        with open(lst, "w", encoding="utf-8") as lf:
                            lf.write(f"file '{os.path.abspath(p1)}'\n")
                            lf.write(f"file '{os.path.abspath(p2)}'\n")
                        cmd_cat = [
                            "ffmpeg", "-y", "-threads", "0",
                            "-f", "concat", "-safe", "0", "-i", lst,
                            "-c", "copy",
                            "-movflags", "+faststart",
                            "-progress", "pipe:1",
                            "-nostats",
                            output_path,
                        ]
                        await run_ffmpeg_with_progress(
                            cmd=cmd_cat,
                            expected_out_dur=expected_out_dur,
                            progress_callback=progress_callback,
                            cancel_event=cancel_event,
                        )
                        if os.path.isfile(output_path) and os.path.getsize(output_path) > 1024:
                            actual_d = await _quick_duration(output_path)
                            if actual_d >= 0.4 and abs(actual_d - expected_out_dur) <= max(4.0, expected_out_dur * 0.25):
                                return out_w, out_h
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                finally:
                    for tf in (p1, p2, lst):
                        if os.path.isfile(tf):
                            try:
                                os.remove(tf)
                            except OSError:
                                pass
                if os.path.isfile(output_path):
                    try:
                        os.remove(output_path)
                    except OSError:
                        pass

            # ধাপ গ: ডাইরেক্ট কী-ফ্রেম স্ট্রিম-কপি (~০.৫-১.৫ সে.)
            _ = smart_tried
            cmd_copy = [
                "ffmpeg", "-y", "-threads", "0",
                "-ss", f"{direct_seek:.3f}", "-noaccurate_seek",
                "-i", input_path,
                "-t", f"{direct_dur:.3f}",
                "-map", "0:v:0",
                "-map", "0:a?",
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                "-nostats",
                output_path,
            ]
            try:
                await run_ffmpeg_with_progress(
                    cmd=cmd_copy,
                    expected_out_dur=direct_dur,
                    progress_callback=progress_callback,
                    cancel_event=cancel_event,
                )
                if os.path.isfile(output_path) and os.path.getsize(output_path) > 1024:
                    actual_d = await _quick_duration(output_path)
                    if actual_d >= 0.4:
                        return out_w, out_h
            except asyncio.CancelledError:
                raise
            except Exception:
                if os.path.isfile(output_path):
                    try:
                        os.remove(output_path)
                    except OSError:
                        pass

    # ফ্রেম-অ্যাকুরেট বা ম্যানুয়াল রি-এনকোড কাটিং
    cmd_enc = [
        "ffmpeg", "-y", "-threads", "0",
        "-ss", f"{safe_start:.3f}",
        "-i", input_path,
        "-t", f"{expected_out_dur:.3f}",
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", config.FFMPEG_PRESET,
        "-crf", "24",
        "-x264-params", "rc-lookahead=0:sync-lookahead=0",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", config.AUDIO_BITRATE,
        "-ac", "2",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        output_path,
    ]
    await run_ffmpeg_with_progress(
        cmd=cmd_enc,
        expected_out_dur=expected_out_dur,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
    )
    probed = await probe_video(output_path)
    return probed.width, probed.height


async def rearrange_trim_and_move_end(
    input_path: str,
    output_path: str,
    video_info: VideoInfo,
    trim_start_sec: float,
    trim_end_sec: float,
    move_end_sec: float,
    fast_copy: bool = True,
    progress_callback: Optional[Callable[[float, float, float, str, str, float], Awaitable[None]]] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> tuple[int, int]:
    """
    ভিডিওর শুরু থেকে trim_start_sec ও শেষ থেকে trim_end_sec বাদ দিয়ে,
    বাকি অংশের শেষ থেকে move_end_sec কেটে একদম সামনে (শুরুতে) বসায়:
    [শেষ থেকে নেওয়া অংশ] + [বাকি আগের অংশ]।
    """
    total_dur = float(video_info.duration or 0.0)
    if total_dur <= 0.1:
        total_dur = await _quick_duration(input_path)

    trim_st = max(0.0, float(trim_start_sec or 0.0))
    trim_en = max(0.0, float(trim_end_sec or 0.0))
    move_end = max(0.0, float(move_end_sec or 0.0))

    eff_start = trim_st
    eff_end = max(0.0, total_dur - trim_en)
    kept_dur = eff_end - eff_start
    if kept_dur < 1.0:
        raise RuntimeError("শুরু ও শেষ থেকে এত বেশি বাদ দিলে ভিডিওতে আর কিছু বাকি থাকে না!")

    if move_end <= 0.05:
        return await split_video_cut_part(
            input_path=input_path,
            output_path=output_path,
            video_info=video_info,
            start_sec=eff_start,
            segment_duration=kept_dur,
            fast_copy=fast_copy,
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )

    if move_end >= kept_dur - 0.5:
        raise RuntimeError(
            "শুরু/শেষ কাটার পর যতটুকু ভিডিও বাকি থাকে, শেষ থেকে সামনে আনার সময় তার চেয়ে কম হতে হবে!"
        )

    tail_start = eff_end - move_end
    tail_dur = move_end
    body_start = eff_start
    body_dur = kept_dur - move_end

    if fast_copy:
        tail_part = f"{output_path}.mv_front.mp4"
        body_part = f"{output_path}.mv_back.mp4"
        cat_list = f"{output_path}.mv_list.txt"
        try:
            await split_video_cut_part(
                input_path=input_path,
                output_path=tail_part,
                video_info=video_info,
                start_sec=tail_start,
                segment_duration=tail_dur,
                fast_copy=True,
                progress_callback=None,
                cancel_event=cancel_event,
            )
            await split_video_cut_part(
                input_path=input_path,
                output_path=body_part,
                video_info=video_info,
                start_sec=body_start,
                segment_duration=body_dur,
                fast_copy=True,
                progress_callback=None,
                cancel_event=cancel_event,
            )
            with open(cat_list, "w", encoding="utf-8") as lf:
                lf.write(f"file '{os.path.abspath(tail_part)}'\n")
                lf.write(f"file '{os.path.abspath(body_part)}'\n")

            cmd_cat = [
                "ffmpeg", "-y", "-threads", "0",
                "-f", "concat", "-safe", "0", "-i", cat_list,
                "-c", "copy",
                "-movflags", "+faststart",
                "-progress", "pipe:1",
                "-nostats",
                output_path,
            ]
            await run_ffmpeg_with_progress(
                cmd=cmd_cat,
                expected_out_dur=kept_dur,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            if os.path.isfile(output_path) and os.path.getsize(output_path) > 1024:
                actual_d = await _quick_duration(output_path)
                if actual_d >= 0.5 and abs(actual_d - kept_dur) <= max(6.0, kept_dur * 0.25):
                    probed = await probe_video(output_path)
                    if probed.width > 0 and probed.height > 0:
                        return probed.width, probed.height
        except asyncio.CancelledError:
            raise
        except Exception:
            if os.path.isfile(output_path):
                try:
                    os.remove(output_path)
                except OSError:
                    pass
        finally:
            for tf in (tail_part, body_part, cat_list):
                if os.path.isfile(tf):
                    try:
                        os.remove(tf)
                    except OSError:
                        pass

    # ফ্রেম-অ্যাকুরেট সিঙ্গেল-পাস রি-এনকোড ([শেষ থেকে নেওয়া অংশ] + [আগের বাকি অংশ])
    out_w = video_info.width if video_info.width > 0 else 1280
    out_h = video_info.height if video_info.height > 0 else 720
    out_w = max(2, (out_w // 2) * 2)
    out_h = max(2, (out_h // 2) * 2)

    cmd = ["ffmpeg", "-y", "-threads", "0"]
    if tail_start > 0.05:
        cmd.extend(["-ss", f"{tail_start:.3f}"])
    cmd.extend(["-t", f"{tail_dur:.3f}", "-i", input_path])
    if body_start > 0.05:
        cmd.extend(["-ss", f"{body_start:.3f}"])
    cmd.extend(["-t", f"{body_dur:.3f}", "-i", input_path])

    filters = [
        f"[0:v]setpts=PTS-STARTPTS,scale={out_w}:{out_h}:flags=fast_bilinear,setsar=1,format=yuv420p[v0]",
        f"[1:v]setpts=PTS-STARTPTS,scale={out_w}:{out_h}:flags=fast_bilinear,setsar=1,format=yuv420p[v1]",
    ]
    if video_info.has_audio:
        fmt_a = "aresample=48000:async=1,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo"
        filters.extend([
            f"[0:a]asetpts=PTS-STARTPTS,{fmt_a}[a0]",
            f"[1:a]asetpts=PTS-STARTPTS,{fmt_a}[a1]",
            "[v0][a0][v1][a1]concat=n=2:v=1:a=1[vout][aout]",
        ])
        map_args = ["-map", "[vout]", "-map", "[aout]", "-c:a", "aac", "-b:a", config.AUDIO_BITRATE, "-ac", "2"]
    else:
        filters.append("[v0][v1]concat=n=2:v=1:a=0[vout]")
        map_args = ["-map", "[vout]", "-an"]

    cmd.extend([
        "-filter_complex", ";".join(filters),
        *map_args,
        "-c:v", "libx264",
        "-preset", config.FFMPEG_PRESET,
        "-crf", "22",
        "-x264-params", "rc-lookahead=0:sync-lookahead=0",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        output_path,
    ])
    await run_ffmpeg_with_progress(
        cmd=cmd,
        expected_out_dur=kept_dur,
        progress_callback=progress_callback,
        cancel_event=cancel_event,
    )
    probed = await probe_video(output_path)
    return probed.width, probed.height

