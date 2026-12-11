"""Caption word-by-word sebagai file ASS (satu sumber untuk render).

Kata dikelompokkan per 1-3 kata. Kata yang sedang diucapkan diberi warna highlight.
"""
import re

DEFAULT_STYLE = {
    "font_family": "Arial",
    "font_size": 82,           # pada tinggi 1920; diskalakan ke resolusi output
    "color": "#FFFFFF",
    "highlight_color": "#FFD400",
    "outline_color": "#000000",
    "outline_px": 6,
    "bold": 1,
    "uppercase": 1,
    "words_per_line": 3,
    "position_y": 0.70,
}


def ass_color(hex_, alpha="00"):
    h = hex_.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha}{b}{g}{r}".upper()


def is_editorial(st):
    return st.get("id") == "builtin-editorial-lime" or st.get("font_family") == "Playfair Display"


def ass_time(t):
    t = max(0.0, t)
    cs = int(round(t * 100))
    return f"{cs // 360000}:{(cs // 6000) % 60:02d}:{(cs // 100) % 60:02d}.{cs % 100:02d}"


def clean(text):
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def group_words(words, max_words):
    groups, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        brk = (
            len(cur) >= max_words
            or re.search(r"[.,?!…;:]$", w["t"])
            or (nxt is not None and nxt["s"] - w["e"] > 0.5)
            or nxt is None
        )
        if brk:
            groups.append(cur)
            cur = []
    return groups


def build_ass(words, clip_start, clip_end, width, height, style=None, overrides=None, positions=None,
              subtitles=True, title=None, title_y=0.10, watermark_text="", watermark_pos="tr",
              watermark_opacity=0.85, segments=None, promo_text=""):
    """words: transkrip penuh [{t,s,e}]. Kembalikan teks file ASS untuk satu klip.

    positions: [(s, e, y)] posisi vertikal caption (0..1) per rentang waktu klip.
    y=None berarti posisi bawaan gaya. e=0 di segmen terakhir = sampai akhir.
    title: judul hook yang tampil di 3 detik pertama (None = tidak ada).
    segments: daftar segmen sumber [(src_s, src_e), ...] untuk mode Hook 5 detik di depan.
    """
    st = {**DEFAULT_STYLE, **(style or {})}
    overrides = overrides or {}
    scale = height / 1920
    if width > height:  # landscape: caption relatif ke tinggi lebih kecil
        scale = height / 1080 * 0.75
    size = max(18, round(st["font_size"] * scale))
    outline = max(1, round(st["outline_px"] * scale))
    editorial = is_editorial(st)

    def y_at(t):
        yy = None
        for k, (ps, pe, py) in enumerate(positions or []):
            last = k == len(positions) - 1
            if ps <= t and (t < pe or last or pe <= ps):
                yy = py
                break
        return round(height * (yy if yy is not None else st["position_y"]))
    base, hi = ass_color(st["color"]), ass_color(st["highlight_color"])

    segs = list(segments) if segments else [(clip_start, clip_end)]
    total_dur = sum(max(0.0, e - s) for s, e in segs)

    if editorial:
        # Gaya Editorial Duo: 2 layer (layer 0 = soft neon glow, layer 1 = teks tajam tanpa blur)
        cap_style = (f"Style: Cap,Poppins SemiBold,{size},{base},{base},&H00000000,"
                     "&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,40,40,0,1\n")
    elif st.get("box"):
        # BorderStyle 3 = kotak solid; libass memakai OutlineColour sebagai warna kotak
        cap_style = (f"Style: Cap,{st['font_family']},{size},{base},{base},{ass_color(st['outline_color'])},"
                     f"&H00000000,{-1 if st['bold'] else 0},0,0,0,100,100,0,0,3,{outline},0,5,40,40,0,1\n")
    else:
        cap_style = (f"Style: Cap,{st['font_family']},{size},{base},{base},{ass_color(st['outline_color'])},"
                     f"&H80000000,{-1 if st['bold'] else 0},0,0,0,100,100,0,0,1,{outline},{max(1, outline // 2)},"
                     "5,40,40,0,1\n")
    tsize = max(16, round(76 * scale))
    title_style = (f"Style: Title,Poppins ExtraBold,{tsize},&H00111111,&H00111111,&H00FFFFFF,&H00000000,"
                   f"0,0,0,0,100,100,0,0,3,{max(2, round(16 * scale))},0,5,60,60,0,1\n")

    a = f"{round((1 - max(0.05, min(1.0, watermark_opacity))) * 255):02X}"
    wm_style = (f"Style: WM,Poppins SemiBold,{max(14, round(44 * scale))},&H{a}FFFFFF,&H{a}FFFFFF,&H{a}000000,"
                f"&H{a}000000,0,0,0,0,100,100,0,0,1,{max(1, round(3 * scale))},0,7,0,0,0,1\n")
    promo_style = (f"Style: Promo,Poppins SemiBold,{max(16, round(38 * scale))},&H00FFFFFF,&H00FFFFFF,"
                   f"&HCC000000,&HCC000000,0,0,0,0,100,100,0,0,3,{max(1, round(2 * scale))},0,2,"
                   f"{round(width * 0.06)},{round(width * 0.06)},{round(height * 0.11)},1\n")

    head = (
        "[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        + cap_style
        + title_style + wm_style + promo_style + "\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    if title and title.strip():
        dur = min(3.0, total_dur)
        lines.append(f"Dialogue: 2,{ass_time(0)},{ass_time(dur)},Title,,0,0,0,,"
                     f"{{\\pos({width // 2},{round(height * title_y)})\\fad(150,250)\\q0}}{clean(title.strip())}")
    if watermark_text:
        m = round(width * 0.03)
        an = {"tl": 7, "tr": 9, "bl": 1, "br": 3}.get(watermark_pos, 9)
        x = m if an in (7, 1) else width - m
        y = m if an in (7, 9) else height - m
        lines.append(f"Dialogue: 3,{ass_time(0)},{ass_time(total_dur + 1)},WM,,0,0,0,,"
                     f"{{\\an{an}\\pos({x},{y})}}{clean(watermark_text)}")
    if promo_text and promo_text.strip():
        promo = "\\N".join(clean(line.strip()) for line in promo_text.splitlines() if line.strip())
        lines.append(f"Dialogue: 3,{ass_time(0)},{ass_time(total_dur + 1)},Promo,,0,0,0,,{promo}")
    if subtitles:
        offset = 0.0
        max_w = max(1, int(st["words_per_line"] or 3))
        hi_sz = max(24, round(size * 1.78))
        glow_bord = max(2, round(7 * scale))
        glow_blur = max(4, round(11 * scale))
        lead_bord = max(2, round(max(2.5, float(st["outline_px"])) * scale))
        lead_blur = max(2, round(5 * scale))
        hi_glow_c = ass_color(st["highlight_color"], "72")
        lead_glow_c = ass_color(st["outline_color"], "55")
        for seg_s, seg_e in segs:
            seg_dur = max(0.0, seg_e - seg_s)
            sel = []
            for idx, w in enumerate(words):
                if w["e"] <= seg_s or w["s"] >= seg_e:
                    continue
                t = overrides.get(str(idx), w["t"])
                if not t.strip():
                    continue
                sel.append({
                    "t": t.strip(),
                    "s": offset + (max(w["s"], seg_s) - seg_s),
                    "e": offset + (min(w["e"], seg_e) - seg_s),
                })
            groups = group_words(sel, max_w)
            seg_end_out = offset + seg_dur
            for gi, g in enumerate(groups):
                g_end = g[-1]["e"]
                nxt_start = groups[gi + 1][0]["s"] if gi + 1 < len(groups) else seg_end_out
                hold = min(nxt_start, g_end + 0.4, seg_end_out)
                emp_idx = len(g) - 1
                for wi, w in enumerate(g):
                    s = w["s"]
                    e = g[wi + 1]["s"] if wi + 1 < len(g) else hold
                    if e <= s:
                        continue
                    if editorial:
                        pos = f"{{\\pos({width // 2},{y_at(s)})}}"
                        glow_parts, fill_parts = [], []
                        for k in range(wi + 1):
                            x = g[k]
                            txt = clean(x["t"].upper() if st["uppercase"] else x["t"])
                            if k == emp_idx:
                                fade_g = "\\3a&HFF&\\t(0,120,\\3a&H72&)"
                                fade_f = "\\1a&HFF&\\t(0,120,\\1a&H00&)"
                                glow_parts.append(
                                    f"{{\\fnPlayfair Display\\i1\\b0\\fs{hi_sz}\\1a&HFF&\\3c{hi_glow_c}"
                                    f"\\bord{glow_bord}\\blur{glow_blur}\\shad0{fade_g}}}{txt}"
                                )
                                fill_parts.append(
                                    f"{{\\fnPlayfair Display\\i1\\b0\\fs{hi_sz}\\1c{hi}"
                                    f"\\bord0\\blur0\\shad0{fade_f}}}{txt}"
                                )
                            else:
                                glow_parts.append(
                                    f"{{\\fnPoppins SemiBold\\i0\\b0\\fs{size}\\1a&HFF&\\3c{lead_glow_c}"
                                    f"\\3a&H55&\\bord{lead_bord}\\blur{lead_blur}\\shad0}}{txt}"
                                )
                                fill_parts.append(
                                    f"{{\\fnPoppins SemiBold\\i0\\b0\\fs{size}\\1c{base}"
                                    f"\\1a&H00&\\bord0\\blur0\\shad0}}{txt}"
                                )
                        lines.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,{pos}{' '.join(glow_parts)}")
                        lines.append(f"Dialogue: 1,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,{pos}{' '.join(fill_parts)}")
                    else:
                        parts = []
                        for k, x in enumerate(g):
                            txt = clean(x["t"].upper() if st["uppercase"] else x["t"])
                            parts.append(f"{{\\c{hi}}}{txt}{{\\c{base}}}" if k == wi else txt)
                        text = " ".join(parts)
                        lines.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Cap,,0,0,0,,{{\\pos({width // 2},{y_at(s)})}}{text}")
            offset = seg_end_out
    return head + "\n".join(lines) + "\n"
