"""Extract timestamped key points from a podcast transcript."""
import re

from config import PROVIDERS
from detect import PROVIDER_WINDOW_WORDS, build_units, chat, fmt_time, parse_json, windows


SYSTEM = """Kamu editor podcast. Ambil sampai 5 gagasan penting yang benar-benar didukung transkrip
dari bagian ini: ide utama, saran praktis, cerita bermakna, keputusan, atau kesimpulan.
Tulis ringkas dalam bahasa transkrip. Abaikan basa-basi, pengulangan, iklan, dan klaim yang tidak
didukung. Nomor baris menunjukkan waktu, bukan label pembicara; jangan mengarang identitas atau
mengatribusikan ucapan kepada pembicara tertentu jika transkrip tidak membuatnya jelas.
Balas hanya JSON: {"highlights":[{"line":<nomor baris>,"point":"<gagasan penting>"}]}"""


FOCUS_INSTRUCTIONS = {
    "host": (
        "Fokus host (best effort): utamakan gagasan dan rangkuman yang jelas berasal dari host. "
        "Jika transkrip tidak memungkinkan membedakan host dari tamu, jangan menebak; ambil poin "
        "terpenting dari percakapan dan jangan mengarang atribusi."
    ),
    "everyone": (
        "Cakup semua pembicara secara seimbang; pilih gagasan penting dari host maupun tamu dan "
        "jangan mengarang atribusi pembicara."
    ),
}


def analyze(transcript, provider, model, key, job, focus="host", emit=None):
    """Return bounded, timestamped takeaways. The transcript has no diarization labels."""
    if not key:
        raise RuntimeError(f"API key {PROVIDERS[provider]['label']} belum diisi. Buka Pengaturan.")
    if focus not in FOCUS_INSTRUCTIONS:
        raise ValueError("Fokus pembicara podcast tidak dikenal")
    units = build_units(transcript["words"])
    if not units:
        return []
    wins = windows(units, limit=PROVIDER_WINDOW_WORDS.get(provider, 1800))
    highlights = []
    seen = set()
    for wi, idxs in enumerate(wins):
        lines = "\n".join(
            f"[{i}] ({fmt_time(units[i]['s'])}) {units[i]['text']}" for i in idxs
        )
        user = (
            f"{FOCUS_INSTRUCTIONS[focus]}\n"
            "Pilih sampai 5 poin yang berbeda. Nomor baris harus berasal dari bagian ini. "
            "Jika tidak ada poin penting, kembalikan daftar kosong.\n\n"
            f"TRANSKRIP:\n{lines}"
        )
        if emit:
            emit("progress", stage="detect", pct=round((wi + 1) * 5 / len(wins), 1),
                 detail=f"Mengambil poin penting podcast {wi + 1} dari {len(wins)}")
        raw = chat(provider, model, key, SYSTEM, user, job, max_tokens=700)
        data = parse_json(raw)
        if not isinstance(data.get("highlights"), list):
            raise ValueError("Analisis podcast tidak mengembalikan daftar poin penting")
        for item in data["highlights"]:
            if not isinstance(item, dict):
                continue
            try:
                line = int(item["line"])
            except (KeyError, TypeError, ValueError):
                continue
            point = item.get("point")
            if line not in idxs or not isinstance(point, str):
                continue
            point = re.sub(r"\s+", " ", point).strip()[:300]
            key_point = point.casefold()
            if not point or key_point in seen:
                continue
            seen.add(key_point)
            highlights.append({"s": round(units[line]["s"], 3), "text": point})
            if len(highlights) >= 20:
                return highlights
    return highlights
