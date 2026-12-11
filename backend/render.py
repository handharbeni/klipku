"""Tahap render: satu pass ffmpeg = potong + crop/scale per format + caption ASS + encode.

M1: crop statis (tengah). Face tracking masuk di M2 dan akan mengganti posisi crop.
"""
import json
import os
import re
from pathlib import Path

import tracking
from captions import build_ass
from config import FFMPEG, merged_fonts_dir

SIZES = {
    "916": {"720p": (720, 1280), "1080p": (1080, 1920), "2k": (1440, 2560), "4k": (2160, 3840)},
    "square": {"720p": (720, 720), "1080p": (1080, 1080), "2k": (1440, 1440), "4k": (2160, 2160)},
    "landscape": {"720p": (1280, 720), "1080p": (1920, 1080), "2k": (2560, 1440), "4k": (3840, 2160)},
}


def even(x):
    return int(round(x / 2)) * 2


def out_size(fmt, resolution):
    key = "square" if fmt == "square" else "landscape" if fmt == "landscape" else "916"
    return SIZES[key].get(resolution, SIZES[key]["1080p"])


def ff_path(p: Path) -> str:
    """Escape path untuk argumen filter ffmpeg (C:\\x -> C\\:/x, apostrof di-escape)."""
    s = str(Path(p).resolve()).replace("\\", "/")
    return s.replace(":", "\\:").replace("'", "\\'")


def rel_filter_path(target: Path, base: Path) -> str:
    """Path relatif berslash maju untuk filter ffmpeg. Lain drive: pakai ff_path absolut."""
    try:
        rel = os.path.relpath(target, base).replace("\\", "/")
    except ValueError:
        return "'" + ff_path(target) + "'"
    if re.search(r"[\s'\\:,;\[\]=]", rel):
        return "'" + ff_path(target) + "'"
    return rel


def center_crop(src_w, src_h, ratio):
    """Kotak crop terbesar dengan rasio w/h tertentu, di tengah sumber."""
    if src_w / src_h > ratio:
        h = src_h
        w = even(h * ratio)
    else:
        w = src_w
        h = even(w / ratio)
    return w, h, even((src_w - w) / 2), even((src_h - h) / 2)


def _crop(box, W, H):
    w, h, x, y = box
    return f"crop={w}:{h}:{x}:{y},scale={W}:{H}:flags=lanczos,setsar=1"


def _layout_filter(seg, W, H, tag):
    """Filter untuk satu segmen."""
    if seg["kind"] == "fit-gameplay":
        return _fit_filter(W, H)
    if seg["kind"] in ("dual", "gaming"):
        top = seg.get("top", H // 2 // 2 * 2)
        filters = [
            _crop(box, W, height) if box else _fit_filter(W, height)
            for box, height in zip(seg["boxes"], (top, H - top))
        ]
        return (f"split=2[{tag}a][{tag}b];[{tag}a]{filters[0]}[{tag}ta];"
                f"[{tag}b]{filters[1]}[{tag}tb];[{tag}ta][{tag}tb]vstack=inputs=2")
    return _crop(seg["boxes"][0], W, H)


def _fit_filter(w, h, y=0.5, color="#000000"):
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)*{y}:color={color},setsar=1")


def segments_graph(segs, W, H):
    """Gabungkan segmen berlayout beda dalam satu filter_complex -> [base]."""
    if len(segs) == 1:
        return f"[0:v]{_layout_filter(segs[0], W, H, 'q0')}[base]"
    n = len(segs)
    parts = [f"[0:v]split={n}" + "".join(f"[i{k}]" for k in range(n))]
    for k, sg in enumerate(segs):
        end = "" if k == n - 1 else f":end={sg['e']:.4f}"
        parts.append(f"[i{k}]trim=start={sg['s']:.4f}{end},setpts=PTS-STARTPTS,{_layout_filter(sg, W, H, f'q{k}')}[s{k}]")
    parts.append("".join(f"[s{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=0,setsar=1[base]")
    return ";".join(parts)


def gameplay_avoid_facecam(bx, bw, fc, src_w, max_shift=0.12):
    """Geser crop gameplay (bawah) supaya kotak facecam tidak ikut terpotong di pinggirnya.

    Hanya bergeser kalau cukup kecil (<= 12% lebar sumber); kalau facecam ada di tengah, biarkan.
    """
    if not fc:
        return bx
    if fc.get("rect"):
        x0, x1 = fc["rect"][0] * src_w, fc["rect"][2] * src_w
    else:  # tepi kotak tidak ketemu: perkirakan lebar webcam sekitar 3x lebar wajah
        x0, x1 = (fc["cx"] - fc["w"] * 1.5) * src_w, (fc["cx"] + fc["w"] * 1.5) * src_w
    left, right = bx, bx + bw
    if x1 <= left or x0 >= right:
        return bx  # tidak beririsan
    limit = src_w * max_shift
    if (x0 + x1) / 2 > (left + right) / 2:   # facecam di sisi kanan crop: geser ke kiri
        shift = right - x0
        nb = bx - shift
    else:                                     # facecam di sisi kiri crop: geser ke kanan
        shift = x1 - left
        nb = bx + shift
    if shift > limit or nb < 0 or nb + bw > src_w:
        return bx
    return even(nb)


def _manual_crop_box(rect, ratio, src_w, src_h):
    """Ubah kotak manual ternormalisasi [x,y,w,h] (0..1) jadi piksel (w,h,x,y) berasio tepat."""
    rx = max(0.0, min(1.0, float(rect[0]))) * src_w
    ry = max(0.0, min(1.0, float(rect[1]))) * src_h
    rw = max(0.05, min(1.0, float(rect[2]))) * src_w
    rh = max(0.05, min(1.0, float(rect[3]))) * src_h
    rw = min(rw, src_w - rx)
    rh = min(rh, src_h - ry)
    cx, cy = rx + rw / 2, ry + rh / 2
    if rw / max(rh, 1.0) > ratio:
        h = rh
        w = h * ratio
    else:
        w = rw
        h = w / ratio
    return tracking._fit(w, h, cx - w / 2, cy - h / 2, src_w, src_h)


def manual_fill(sw, sh, ratio, opts):
    w, h, _, _ = center_crop(sw, sh, ratio)
    zoom = opts.get("zoom", 1)
    w, h = max(2, w / zoom), max(2, h / zoom)
    return tracking._fit(w, h, (sw - w) * opts.get("x", 0.5), (sh - h) * opts.get("y", 0.5), sw, sh)


def format_layout(fmt, src_w, src_h, W, H, gaming_split=0.40, analysis=None, gaming_crop=None, framing=None):
    """Koordinat crop (w,h,x,y) dan tinggi panel dalam piksel output untuk editor dan FFmpeg."""
    opts = framing or {}
    mode = opts.get("mode", "auto")
    if fmt == "blurbg916" or mode == "fit" or (fmt == "landscape" and mode == "auto"):
        kind = "blur" if (opts.get("background") or ("blur" if fmt == "blurbg916" else "black")) == "blur" else "fit"
        color = opts.get("color")
        if opts.get("background") != "solid" or not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
            color = "#000000"
        return [{"s": 0.0, "e": 0.0, "kind": kind, "y": opts.get("y", 0.5), "color": color,
                 "blur": opts.get("blur", 24), "dim": opts.get("dim", 0.08)}]
    if fmt != "gaming916" and mode == "fill":
        box = manual_fill(src_w, src_h, W / H, opts)
        return [{"s": 0.0, "e": 0.0, "kind": "single", "boxes": [box]}]
    if fmt in ("face916", "square"):
        if analysis and analysis.get("shots"):
            segs = tracking.layout_segments(analysis, W / H, src_w, src_h, allow_dual=(fmt == "face916"))
        else:
            w, h, x, y = center_crop(src_w, src_h, W / H)
            segs = [{"s": 0.0, "e": 0.0, "kind": "single", "boxes": [(w, h, x, y)]}]
        if fmt == "face916" and analysis and opts.get("shots"):
            overrides = {(round(item["s"], 4), round(item["e"], 4)): item for item in opts["shots"]}
            for shot in segs:
                chosen = overrides.get((round(shot["s"], 4), round(shot["e"], 4)))
                if chosen:
                    shot.update(kind="single", boxes=[manual_fill(src_w, src_h, W / H, chosen)])
        return segs
    if fmt == "gaming916":
        gc = gaming_crop or {}
        manual = gc.get("mode") == "manual"
        ranges = (analysis or {}).get("facecams") if not manual else None
        if not ranges:
            ranges = [{"s": 0.0, "e": 0.0, "facecam": (analysis or {}).get("facecam")}]
        return [_gaming_layout(seg, src_w, src_h, W, H, gaming_split, gc) for seg in ranges]
    raise ValueError(f"format tidak dikenal: {fmt}")


def _gaming_layout(seg, sw, sh, W, H, split, gc):
    top_h = even(H * split)
    bot_h = H - top_h
    manual = gc.get("mode") == "manual"
    fc = seg["facecam"]
    if not manual and not fc and gc.get("no_facecam") == "fit":
        return {**seg, "kind": "fit-gameplay"}
    if manual and gc.get("facecam"):
        top = _manual_crop_box(gc["facecam"], W / top_h, sw, sh)
    elif fc:
        top = tracking.facecam_box(fc, W / top_h, sw, sh)
    else:
        w, h, _, _ = center_crop(sw, sh, W / top_h)
        w, h = max(2, even(w / 2)), max(2, even(h / 2))
        top = (w, h, even((sw - w) / 2), 0)

    if gc.get("gameplay_fit"):
        bottom = None
    elif manual and gc.get("gameplay"):
        bottom = _manual_crop_box(gc["gameplay"], W / bot_h, sw, sh)
    else:
        w, h, x, y = center_crop(sw, sh, W / bot_h)
        bottom = (w, h, gameplay_avoid_facecam(x, w, fc, sw), y)
    if gc.get("swap"):
        top, bottom, top_h = bottom, top, bot_h
    return {**seg, "kind": "gaming", "top": top_h, "boxes": [top, bottom]}


def video_graph(fmt, src_w, src_h, W, H, gaming_split=0.40, analysis=None, gaming_crop=None, framing=None):
    segs = format_layout(fmt, src_w, src_h, W, H, gaming_split, analysis, gaming_crop, framing)
    if segs[0]["kind"] not in ("fit", "blur"):
        pos = [(s["s"], s["e"], s["top"] / H if s["kind"] == "gaming"
                else 0.5 if s["kind"] == "dual" else None) for s in segs]
        return segments_graph(segs, W, H), pos
    fit = f"scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos"
    shot = segs[0]
    y = shot.get("y", 0.5)
    if shot["kind"] == "fit":
        return f"[0:v]{_fit_filter(W, H, y, shot['color'])}[base]", None
    if shot["kind"] == "blur":
        radius = min(shot["blur"], min(W, H) // 4)
        dim = shot["dim"]
        return (f"[0:v]split=2[bg][fg];"
                f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur={radius}:2,drawbox=0:0:iw:ih:color=black@{dim}:t=fill[bgb];"
                f"[fg]{fit}[fgs];[bgb][fgs]overlay=(W-w)/2:(H-h)*{y},setsar=1[base]"), None




def parse_clip_segments(clip: dict) -> list[dict]:
    """Parse kolom clips.segments (JSON/list) menjadi daftar [{"s": float, "e": float, "note": str}, ...]."""
    import json
    raw = clip.get("segments")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raw = []
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        try:
            if isinstance(item, dict):
                s, e = float(item["s"]), float(item["e"])
                note = str(item.get("note") or "")[:80].strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                s, e = float(item[0]), float(item[1])
                note = ""
            else:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if s >= 0 and e - s >= 0.4:
            out.append({"s": round(s, 3), "e": round(e, 3), "note": note})
    return out


def clip_segments(clip: dict, source_dur: float | None = None) -> list[tuple[float, float]]:
    """Kembalikan daftar segmen sumber [(s, e), ...] untuk klip.

    - Kompilasi (segments tidak kosong): daftar potongan [(s1, e1), (s2, e2), ...].
      Jika hook_clip_on juga aktif (>=2 segmen), tambahkan teaser 5 dtk dari peak_s di awal bila belum di awal.
    - Normal: [(start_s, end_s)]
    - Hook 5 dtk di depan (hook_clip_on=1):
      [(h_start, h_end), (m_start, m_end)]
      = 5 detik momen viral/heatmap di awal, lalu sisa durasinya adalah momen tepat sebelum kejadian itu.
    """
    custom = parse_clip_segments(clip)
    if custom:
        max_e = max(x["e"] for x in custom)
        src_dur = float(source_dur) if source_dur and source_dur > 0 else max_e
        segs = []
        for x in custom:
            s = max(0.0, min(x["s"], src_dur))
            e = max(0.0, min(x["e"], src_dur))
            if e - s >= 0.4:
                segs.append((round(s, 3), round(e, 3)))
        if segs:
            if clip.get("hook_clip_on") and len(segs) >= 2:
                peak = clip.get("peak_s")
                if peak is not None:
                    pk = float(peak)
                    # jika peak berada di segmen selain segmen pertama, taruh teaser 5 dtk di depan
                    first_s, first_e = segs[0]
                    if not (first_s <= pk < first_e):
                        h_s = max(0.0, min(pk, max(0.0, src_dur - 2.5)))
                        h_e = min(src_dur, h_s + 5.0)
                        for ss, se in segs:
                            if ss <= pk < se:
                                h_e = min(se, h_s + 5.0)
                                break
                        if h_e - h_s >= 1.5:
                            segs = [(round(h_s, 3), round(h_e, 3)), *segs]
            return segs

    start, end = float(clip["start_s"]), float(clip["end_s"])
    total = max(3.0, end - start)
    if not clip.get("hook_clip_on") or total < 10.0:
        return [(start, end)]
    src_dur = float(source_dur) if source_dur and source_dur > end else end
    hook_dur = min(5.0, max(2.5, total * 0.25))
    main_dur = max(3.0, total - hook_dur)
    peak = clip.get("peak_s")
    if peak is None:
        peak = start + total * 0.65
    h_start = max(0.0, min(float(peak), max(0.0, src_dur - hook_dur)))
    h_end = min(src_dur, h_start + hook_dur)
    # bagian kedua = momen sebelum kejadian viral (mis. 25 dtk sebelum momen 5 dtk untuk klip 30 dtk)
    if h_start >= 3.0:
        m_end = h_start
        m_start = max(0.0, m_end - main_dur)
        if m_end - m_start < 3.0:
            m_start, m_end = start, min(src_dur, start + main_dur)
    else:
        m_start = start
        m_end = min(src_dur, start + main_dur)
    return [(round(h_start, 3), round(h_end, 3)), (round(m_start, 3), round(m_end, 3))]


def overlay_graph(graph, wm_idx, clip, words, W, H, work, style, watermark, cap_pos, segs, preview=False):
    import json

    fmt = clip["format"]
    start, end = float(clip["start_s"]), float(clip["end_s"])
    wm = watermark or {}
    extra_inputs = []
    if wm.get("mode") == "image" and wm.get("image") and Path(wm["image"]).exists():
        ww = even(W * float(wm.get("size", 0.18)))
        op = max(0.05, min(1.0, float(wm.get("opacity", 0.85))))
        # tinggi logo belum diketahui sebelum scale: pakai overlay dengan ekspresi ukuran (w/h = ukuran logo)
        m = round(W * 0.03)
        pos = wm.get("position", "tr")
        ox = f"{m}" if pos in ("tl", "bl") else f"W-w-{m}"
        oy = f"{m}" if pos in ("tl", "tr") else f"H-h-{m}"
        graph += (f";[{wm_idx}:v]scale={ww}:-2:flags=lanczos,format=rgba,colorchannelmixer=aa={op:.2f}[wm];"
                  f"[base][wm]overlay={ox}:{oy}:format=auto:eof_action=repeat[basew]")
        base_label = "basew"
        extra_inputs = ["-i", str(wm["image"])]
    else:
        base_label = "base"
    wm_text = wm.get("text", "").strip() if wm.get("mode") == "text" else ""

    subs = bool(clip.get("subtitle_on", 1))
    title = clip.get("hook_title") if clip.get("title_overlay") else None
    promo_text = (clip.get("promo_text") or "").strip()
    if subs or title or wm_text or promo_text:
        # judul: Gaming di atas panel facecam, format lain 10% dari atas
        title_y = 0.06 if fmt == "gaming916" else 0.10
        ass = work / ("captions.ass" if preview else f"clip_{clip['id']}.ass")
        ass.write_text(
            build_ass(words, start, end, W, H, style=style,
                      overrides=json.loads(clip.get("caption_overrides") or "{}"), positions=cap_pos,
                      subtitles=subs, title=title, title_y=title_y,
                      watermark_text=wm_text, watermark_pos=wm.get("position", "tr"),
                      watermark_opacity=float(wm.get("opacity", 0.85)),
                      segments=segs, promo_text=promo_text),
            encoding="utf-8",
        )
        # ffmpeg dijalankan dengan cwd=work, jadi ASS & fontsdir dirujuk relatif:
        # tidak ada titik dua / apostrof / spasi dari path user di dalam filtergraph.
        fdir = merged_fonts_dir()
        fontsdir = f":fontsdir={rel_filter_path(fdir, work)}" if fdir.exists() else ""
        graph += f";[{base_label}]ass={ass.name}{fontsdir}[v]"
    else:
        graph += f";[{base_label}]null[v]"

    return graph, extra_inputs


def render_clip(src: Path, src_w, src_h, clip: dict, words, out_path: Path, work: Path, job, style=None,
                analysis=None, watermark=None, on_progress=None, source_dur=None):
    """watermark: {"mode": "off|text|image", "text", "image" (path), "position", "opacity", "size"}"""
    import json

    fmt = clip["format"]
    W, H = out_size(fmt, clip["resolution"])
    gc = json.loads(clip.get("gaming_crop") or "{}")
    segs = clip_segments(clip, source_dur)
    multi = len(segs) >= 2
    framing = json.loads(clip.get("format_options") or "{}").get(fmt)
    graph, cap_pos = video_graph(fmt, src_w, src_h, W, H, clip.get("gaming_split", 0.40), analysis, gc, framing)
    # FFmpeg autorotates each input. Materialize square pixels before any pixel-based crop.
    graph = graph.replace("[0:v]", f"[0:v]scale={src_w}:{src_h},setsar=1,", 1)
    dur = sum(max(0.0, e - s) for s, e in segs)

    if multi:
        input_args = []
        pre = []
        concat_in = []
        n = len(segs)
        for k, (ss, se) in enumerate(segs):
            d = max(0.2, se - ss)
            input_args.extend(["-ss", f"{ss:.3f}", "-t", f"{d:.3f}", "-i", src])
            pre.append(f"[{k}:v]setpts=PTS-STARTPTS[sv{k}]")
            af = ["asetpts=PTS-STARTPTS"]
            if d > 0.08:
                if k > 0:
                    af.append("afade=t=in:st=0:d=0.02")
                if k < n - 1:
                    af.append(f"afade=t=out:st={max(0.0, d - 0.02):.3f}:d=0.02")
            pre.append(f"[{k}:a:0]{','.join(af)}[sa{k}]")
            concat_in.append(f"[sv{k}][sa{k}]")
        prefix = ";".join(pre) + ";" + "".join(concat_in) + f"concat=n={n}:v=1:a=1[rawv][aout];"
        graph = prefix + graph.replace("[0:v]", "[rawv]", 1)
        audio_map = "[aout]"
        wm_idx = n
    else:
        ss, se = segs[0]
        input_args = ["-ss", f"{ss:.3f}", "-t", f"{max(0.2, se - ss):.3f}", "-i", src]
        audio_map = "0:a:0"
        wm_idx = 1

    graph, extra_inputs = overlay_graph(graph, wm_idx, clip, words, W, H, work, style, watermark, cap_pos, segs)

    tmp = out_path.with_name(out_path.stem + ".part.mp4")
    try:
        _encode(job, input_args, dur, graph, audio_map, tmp, work, extra_inputs, on_progress)
    except BaseException:
        tmp.unlink(missing_ok=True)  # batal / gagal: jangan tinggalkan file setengah jadi
        raise
    os.replace(tmp, out_path)

    thumb = work / f"thumb_{clip['id']}.jpg"
    job.run([FFMPEG, "-hide_banner", "-y", "-ss", f"{min(1.5, dur / 2):.2f}", "-i", out_path,
             "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", thumb])
    return thumb


def render_preview(src, src_w, src_h, clip, words, timestamp, work, job, style, analysis, watermark, source_dur):
    """Render satu frame pada timestamp output dengan ASS dan watermark ekspor."""
    import json

    W, H = out_size(clip["format"], clip["resolution"])
    fmt = clip["format"]
    gc = json.loads(clip.get("gaming_crop") or "{}")
    split = clip.get("gaming_split", 0.40)
    segs = clip_segments(clip, source_dur)
    remaining = timestamp = max(0.0, min(timestamp, sum(e - s for s, e in segs) - 0.05))
    source_time = segs[0][0]
    for ss, se in segs:
        if remaining < se - ss:
            source_time = ss + remaining
            break
        remaining -= se - ss

    framing = json.loads(clip.get("format_options") or "{}").get(fmt)
    graph, cap_pos = video_graph(fmt, src_w, src_h, W, H, split, analysis, gc, framing)
    shots = format_layout(fmt, src_w, src_h, W, H, split, analysis, gc, framing)
    if len(shots) > 1:
        shot = next((s for s in shots if timestamp < s["e"]), shots[-1])
        graph = segments_graph([shot], W, H)
    source = f"scale={src_w}:{src_h},setsar=1,setpts=PTS-STARTPTS+{timestamp:.6f}/TB"
    graph = graph.replace("[0:v]", f"[0:v]{source},", 1)
    graph, extra = overlay_graph(graph, 1, clip, words, W, H, work, style, watermark, cap_pos, segs, preview=True)
    out = work / "preview.jpg"
    job.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-ss", f"{source_time:.6f}", "-i", src, *extra,
             "-filter_complex", graph, "-map", "[v]", "-frames:v", "1", "-q:v", "2", out],
            cwd=work, timeout=25)
    return out.read_bytes()


def _encode(job, input_args, dur, graph, audio_map, tmp, work, extra_inputs=(), on_progress=None):
    job.run([
        FFMPEG, "-hide_banner", "-nostats", "-progress", "pipe:1", "-y", *input_args, *extra_inputs,
        "-filter_complex", graph, "-map", "[v]", "-map", audio_map, "-shortest",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", tmp,
    ], cwd=work, timeout=max(300, int(dur * 20)), on_progress=on_progress, total_s=dur)
