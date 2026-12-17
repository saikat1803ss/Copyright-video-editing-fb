import asyncio
import math
import os
from typing import Awaitable, Callable, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, features

import config
from editor import (
    VideoInfo,
    _wrap_text_to_width,
    build_mixed_audio_filters,
    probe_audio,
    run_ffmpeg_with_progress,
)


def compute_tiktok_geometry(src_w: int, src_h: int, canvas_w: int = config.TK_DEFAULT_WIDTH) -> tuple[int, int, int, int, int, int]:
    """
    TikTok 9:16 ফুল-ব্লিড জ্যামিতি হিসাব করে (চারপাশে কোনো কালো ফাঁকা ছাড়াই):
    - উপরে ওভারলে (0..mid_y) ও মাঝখানের ভিডিও (mid_y..mid_y+mid_h) একদম গায়ে গায়ে লেগে থাকবে
    - মাঝখানের ভিডিওর প্রস্থ সবসময় ১০০% ফুল-স্ক্রিন (mid_w = canvas_w, mid_x = 0) হবে
    রিটার্ন করে: (canvas_w, canvas_h, mid_w, mid_h, mid_x, mid_y)
    """
    w = (int(canvas_w) // 2) * 2
    h = (int(round(w * 16.0 / 9.0)) // 2) * 2

    mid_y = (int(round(h * 0.295)) // 2) * 2
    min_mid_h = (int(round(h * 0.26)) // 2) * 2
    max_mid_h = (int(round(h * 0.34)) // 2) * 2

    mid_w = w
    mid_x = 0
    if src_w <= 0 or src_h <= 0:
        nat_h = (int(round(w * 9.0 / 16.0)) // 2) * 2
    else:
        nat_h = (int(round(w * (src_h / src_w))) // 2) * 2
    mid_h = max(min_mid_h, min(max_mid_h, nat_h))

    return w, h, mid_w, mid_h, mid_x, mid_y


def build_tiktok_video_filters(
    target_w: int,
    target_h: int,
    out_fps: int,
    zoom_mode: str = config.DEFAULT_ZOOM_MODE,
) -> list[str]:
    """
    TikTok মাঝখানের ভিডিওর জন্য ফুল-ব্লিড কভার-ক্রপ + জুম ফিল্টার:
    চারপাশে কোনো কালো মার্জিন বা ফাঁকা ছাড়াই পুরো target_w x target_h জায়গা ভরে রাখবে।
    """
    mode = zoom_mode if zoom_mode in config.ZOOM_SETTINGS_MAP else config.DEFAULT_ZOOM_MODE
    _, amp, period, contrast, sat = config.ZOOM_SETTINGS_MAP[mode]

    cover_crop = [
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase:flags=fast_bilinear",
        f"crop={target_w}:{target_h}:(iw-{target_w})/2:(ih-{target_h})/2",
    ]
    if amp <= 0.0 or period <= 0.0:
        return cover_crop

    fps_val = max(12.0, float(out_fps))
    fps_str = f"{fps_val:.3f}".rstrip("0").rstrip(".")
    t1 = fps_val * period
    pre_w = max(target_w, (int(round(target_w * (1.0 + amp))) // 2) * 2)
    pre_h = max(target_h, (int(round(target_h * (1.0 + amp))) // 2) * 2)
    zp = (
        f"zoompan=z='1.0+{amp:.3f}*(0.5-0.5*cos(2*PI*in/{t1:.2f}))':"
        f"d=1:"
        f"x='iw/2-(iw/zoom/2)':"
        f"y='ih/2-(ih/zoom/2)':"
        f"s={target_w}x{target_h}:fps={fps_str}"
    )
    return [
        f"scale={pre_w}:{pre_h}:force_original_aspect_ratio=increase:flags=fast_bilinear",
        f"crop={pre_w}:{pre_h}:(iw-{pre_w})/2:(ih-{pre_h})/2",
        zp,
        f"eq=contrast={contrast:.2f}:saturation={sat:.2f}",
    ]


def render_tiktok_composite_overlay_png(
    output_png: str,
    canvas_w: int,
    canvas_h: int,
    mid_y: int,
    mid_h: int,
    top_overlay_path: Optional[str] = None,
    use_overlay: bool = True,
    title_lines: Optional[list[str]] = None,
    use_text: bool = True,
    font_path: str = config.FONT_PATH,
) -> bool:
    """
    TikTok 9:16 ক্যানভাসের জন্য প্রি-কম্পোজিট স্বচ্ছ PNG তৈরি করে:
    ১. use_overlay=True ও ছবি থাকলে উপরে (0..mid_y) অংশে স্বচ্ছ ফাঁকা ছেঁটে এজ-টু-এজ বসায়
    ২. use_text=True ও টেক্সট থাকলে ২× সুপারস্যাম্পলিংয়ে কালো + সাদা + গ্লোয়িং গোলাপি নিয়োন স্টাইলিশ লেখা আঁকে
    """
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    has_anything = False

    if use_overlay and top_overlay_path and os.path.isfile(top_overlay_path) and mid_y >= 20:
        try:
            with Image.open(top_overlay_path) as ov:
                ov_rgba = ov.convert("RGBA")
                alpha_bbox = ov_rgba.getchannel("A").getbbox()
                if alpha_bbox:
                    ov_rgba = ov_rgba.crop(alpha_bbox)
                fitted = ImageOps.fit(
                    ov_rgba,
                    (canvas_w, mid_y),
                    method=Image.Resampling.LANCZOS,
                    centering=(0.5, 0.5),
                )
                canvas.paste(fitted, (0, 0), fitted)
                has_anything = True
        except Exception:
            pass

    clean_lines = [ln.strip() for ln in (title_lines or []) if ln and ln.strip()]
    has_raqm = bool(features.check("raqm"))
    lower_top = mid_y + mid_h
    lower_avail_h = max(0, canvas_h - lower_top)

    if use_text and clean_lines and lower_avail_h >= 60 and os.path.isfile(font_path) and has_raqm:
        ratio = canvas_w / 720.0
        ss = 2  # শার্প নিয়োন ও সাদা-কালো বর্ডারের জন্য ২× সুপারস্যাম্পলিং
        hi_w = canvas_w * ss
        zone_h = max(120, int(round(lower_avail_h * 0.54)))
        hi_h = zone_h * ss
        hi_ratio = ratio * ss

        max_text_width = int(round(hi_w * 0.94))
        zone_pad_top = int(round(20 * hi_ratio))
        max_text_height = max(int(round(60 * hi_ratio)), int(round(lower_avail_h * 0.42 * ss)))

        hi_dummy = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
        draw_m = ImageDraw.Draw(hi_dummy)
        layout_engine = ImageFont.Layout.RAQM

        chosen_font = None
        chosen_lines = clean_lines
        start_fs = max(44, int(round(56 * hi_ratio)))
        min_fs = max(24, int(round(26 * hi_ratio)))

        for font_size in range(start_fs, min_fs - 1, -2 * ss):
            try:
                font = ImageFont.truetype(font_path, font_size, layout_engine=layout_engine)
            except Exception:
                font = ImageFont.truetype(font_path, font_size)

            wrapped: list[str] = []
            for line in clean_lines:
                wrapped.extend(_wrap_text_to_width(draw_m, line, font, max_text_width))

            line_spacing = max(8, int(font_size * 0.22))
            total_h = 0
            max_w = 0
            for idx, ln in enumerate(wrapped):
                bbox = draw_m.textbbox((0, 0), ln, font=font)
                lw = bbox[2] - bbox[0]
                lh = bbox[3] - bbox[1]
                max_w = max(max_w, lw)
                total_h += lh + (line_spacing if idx < len(wrapped) - 1 else 0)

            if max_w <= max_text_width and total_h <= max_text_height:
                chosen_font = font
                chosen_lines = wrapped
                break

        if chosen_font is None:
            try:
                chosen_font = ImageFont.truetype(font_path, min_fs, layout_engine=layout_engine)
            except Exception:
                chosen_font = ImageFont.truetype(font_path, min_fs)
            chosen_lines = clean_lines

        line_spacing = max(8, int(chosen_font.size * 0.22))
        metrics = []
        total_block_h = 0
        for idx, ln in enumerate(chosen_lines):
            bbox = draw_m.textbbox((0, 0), ln, font=chosen_font)
            lw = bbox[2] - bbox[0]
            lh = bbox[3] - bbox[1]
            metrics.append((ln, lw, lh, bbox[0], bbox[1]))
            total_block_h += lh + (line_spacing if idx < len(chosen_lines) - 1 else 0)

        current_y = zone_pad_top + max(0, (max_text_height - total_block_h) // 5)
        white_sw = max(4, int(round(4.6 * hi_ratio)))
        pink_sw = max(9, int(round(10.5 * hi_ratio)))
        glow_sw = pink_sw + max(4, int(round(3.5 * hi_ratio)))

        # ১. হালকা গ্লোয়িং গোলাপি/ম্যাজেন্টা নিয়োন আভা
        glow_layer = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glow_layer)
        # ২. মূল স্পষ্ট কালো + সাদা + গোলাপি লেয়ার
        crisp_layer = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
        crisp_draw = ImageDraw.Draw(crisp_layer)

        for ln, lw, lh, bx0, by0 in metrics:
            x = (hi_w - lw) // 2 - bx0
            y = current_y - by0

            glow_draw.text(
                (x, y),
                ln,
                font=chosen_font,
                fill=(255, 20, 118, 190),
                stroke_width=glow_sw,
                stroke_fill=(255, 20, 118, 190),
            )
            crisp_draw.text(
                (x, y),
                ln,
                font=chosen_font,
                fill=(255, 18, 115, 255),
                stroke_width=pink_sw,
                stroke_fill=(255, 18, 115, 255),
            )
            crisp_draw.text(
                (x, y),
                ln,
                font=chosen_font,
                fill=(255, 255, 255, 255),
                stroke_width=white_sw,
                stroke_fill=(255, 255, 255, 255),
            )
            crisp_draw.text(
                (x, y),
                ln,
                font=chosen_font,
                fill=(8, 8, 12, 255),
            )
            current_y += lh + line_spacing

        glow_blurred = glow_layer.filter(ImageFilter.GaussianBlur(radius=max(2.0, 3.2 * hi_ratio)))
        combined_hi = Image.alpha_composite(glow_blurred, crisp_layer)
        combined_lo = combined_hi.resize((canvas_w, zone_h), Image.Resampling.LANCZOS)
        canvas.paste(combined_lo, (0, lower_top), combined_lo)
        has_anything = True

    if not has_anything:
        return False

    canvas.save(output_png, "PNG")
    return True


async def process_tiktok_video(
    input_path: str,
    output_path: str,
    video_info: VideoInfo,
    title_lines: list[str],
    canvas_w: int = config.TK_DEFAULT_WIDTH,
    top_overlay_path: Optional[str] = None,
    use_overlay: bool = True,
    use_text: bool = True,
    speed: float = config.DEFAULT_SPEED,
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
) -> tuple[int, int]:
    """
    TikTok 9:16 এডিটিং টুল:
    - মাঝখানে মূল ভিডিও (জুম-ইন/আউট, মিরর, স্পিড)
    - উপরে ঐচ্ছিক ওভারলে ছবি (ছাড়াও এডিট করা যাবে)
    - নিচে ঐচ্ছিক সাদা-গোলাপি-কালো স্টাইলিশ বাংলা লেখা (ছাড়াও এডিট করা যাবে)
    - অডিও ভয়েস চেঞ্জ + ঐচ্ছিক BGM মিক্সিং
    """
    w, h, mid_w, mid_h, mid_x, mid_y = compute_tiktok_geometry(
        video_info.width, video_info.height, canvas_w
    )

    overlay_png_path = f"{output_path}.tk_ov.png"
    has_overlay_png = render_tiktok_composite_overlay_png(
        output_png=overlay_png_path,
        canvas_w=w,
        canvas_h=h,
        mid_y=mid_y,
        mid_h=mid_h,
        top_overlay_path=top_overlay_path,
        use_overlay=use_overlay,
        title_lines=title_lines,
        use_text=use_text,
        font_path=config.FONT_PATH,
    )

    cmd = ["ffmpeg", "-y", "-threads", "0", "-filter_threads", "0", "-filter_complex_threads", "0"]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    if segment_duration is not None and segment_duration > 0:
        cmd.extend(["-t", f"{segment_duration:.3f}"])
    cmd.extend(["-i", input_path])

    next_idx = 1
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
    v_chain: list[str] = []
    if abs(speed - 1.0) >= 0.001:
        v_chain.append(f"setpts=PTS/{speed:.4f}")

    if w <= 540 and video_info.fps > 25.0:
        target_fps = 24
    elif video_info.fps > config.MAX_OUTPUT_FPS + 0.5:
        target_fps = config.MAX_OUTPUT_FPS
    else:
        target_fps = max(15, min(config.MAX_OUTPUT_FPS, int(round(video_info.fps or 24.0))))

    zoom_active = zoom_mode in config.ZOOM_SETTINGS_MAP and config.ZOOM_SETTINGS_MAP[zoom_mode][1] > 0.0
    if zoom_active or (w <= 540 and video_info.fps > 25.0) or (video_info.fps > config.MAX_OUTPUT_FPS + 0.5):
        v_chain.append(f"fps={target_fps}")

    v_chain.extend(
        build_tiktok_video_filters(
            target_w=mid_w,
            target_h=mid_h,
            out_fps=target_fps,
            zoom_mode=zoom_mode,
        )
    )
    if mirror:
        v_chain.append("hflip")
    v_chain.append(f"pad={w}:{h}:{mid_x}:{mid_y}:color=black")
    v_chain.append("setsar=1")
    v_chain.append("format=yuv420p")
    filters.append(f"[0:v]{','.join(v_chain)}[vbase]")

    current_v = "vbase"
    if overlay_idx is not None:
        filters.append(f"[{current_v}][{overlay_idx}:v]overlay=x=0:y=0:eval=init:format=yuv420[vout]")
        current_v = "vout"

    clean_lines = [ln.strip() for ln in title_lines if ln and ln.strip()]
    if use_text and not features.check("raqm") and clean_lines and os.path.isfile(config.FONT_PATH):
        txt_file = f"{output_path}.tk.txt"
        with open(txt_file, "w", encoding="utf-8") as tf:
            tf.write("\n".join(clean_lines))
        safe_font = config.FONT_PATH.replace("\\", "/").replace(":", "\\:")
        safe_txt = txt_file.replace("\\", "/").replace(":", "\\:")
        y_pos = mid_y + mid_h + int(round(h * 0.04))
        filters.append(
            f"[{current_v}]drawtext=fontfile='{safe_font}':textfile='{safe_txt}':"
            f"fontcolor=white:bordercolor=#EC1076:borderw=4:fontsize={int(34 * (w / 720.0))}:x=(w-text_w)/2:y={y_pos}[vtxt]"
        )
        current_v = "vtxt"

    source_seg_dur = segment_duration if segment_duration else video_info.duration
    if start_sec is not None and segment_duration is None:
        source_seg_dur = max(1.0, video_info.duration - start_sec)
    expected_out_dur = max(1.0, source_seg_dur / max(speed, 0.1))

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

    if w <= 540:
        maxrate = config.TK_MAXRATE_540
        bufsize = config.TK_BUFSIZE_540
    elif w <= 720:
        maxrate = config.TK_MAXRATE_720
        bufsize = config.TK_BUFSIZE_720
    else:
        maxrate = config.TK_MAXRATE_1080
        bufsize = config.TK_BUFSIZE_1080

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
        for temp_f in (overlay_png_path, f"{output_path}.tk.txt"):
            if os.path.isfile(temp_f):
                try:
                    os.remove(temp_f)
                except OSError:
                    pass

    return w, h
