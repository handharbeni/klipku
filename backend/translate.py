"""Terjemahan subtitle otomatis per frasa menggunakan provider AI yang dipilih user.

Kata-kata dalam satu klip dikelompokkan menjadi frasa alami (4-10 kata) supaya AI
memahami konteks kalimat penuh, lalu hasil terjemahan dipetakan kembali ke indeks
kata asli sebagai `caption_overrides`. Dengan begitu timing highlight karaoke,
preview Editor, mode kompilasi, dan tombol "Kembalikan semua" tetap bekerja utuh.
"""
import re

from config import PROVIDERS
from detect import AuthError, chat, parse_json
from proc import Cancelled

TARGET_LANGUAGES = {
    "id": "Bahasa Indonesia",
    "en": "English",
    "ms": "Bahasa Melayu",
    "ja": "Japanese (日本語)",
    "ko": "Korean (한국어)",
}

MAX_CHUNKS_PER_CALL = 45


def chunk_indexed_words(items: list[tuple[int, dict]], max_words: int = 8) -> list[list[tuple[int, dict]]]:
    """Kelompokkan [(orig_idx, word_dict), ...] jadi frasa pendek alami (4-8 kata)."""
    chunks, cur = [], []
    for k, (idx, w) in enumerate(items):
        cur.append((idx, w))
        nxt = items[k + 1][1] if k + 1 < len(items) else None
        txt = (w.get("t") or "").strip()
        gap = (nxt["s"] - w["e"]) if nxt else 99.0
        end_sent = bool(re.search(r"[.?!…]$", txt))
        mid_punct = bool(re.search(r"[,;:]$", txt)) and len(cur) >= 4
        if end_sent or mid_punct or gap > 0.45 or len(cur) >= max_words or nxt is None:
            chunks.append(cur)
            cur = []
    return chunks


def _distribute_words(tokens: list[str], n_slots: int) -> list[str]:
    """Petakan M kata terjemahan ke N slot kata asli tanpa kehilangan teks.

    - M == N: 1 kata per slot.
    - M < N : sebar merata dari slot awal sampai slot akhir, slot sisanya kosong ("")
              sehingga timing frasa tetap mencakup awal hingga akhir ucapan.
    - M > N : gabungkan kata berurutan secara seimbang ke N slot (maks 60 karakter/slot).
    """
    if n_slots <= 0:
        return []
    if not tokens:
        return [""] * n_slots
    m = len(tokens)
    if m == n_slots:
        return [t[:60] for t in tokens]
    if m < n_slots:
        out = [""] * n_slots
        if m == 1:
            out[0] = tokens[0][:60]
        else:
            used = set()
            for i, tok in enumerate(tokens):
                pos = round(i * (n_slots - 1) / (m - 1))
                while pos in used and pos + 1 < n_slots:
                    pos += 1
                used.add(pos)
                out[pos] = tok[:60]
        return out
    # m > n_slots: bagi secara merata ke n_slots ember
    out = []
    for k in range(n_slots):
        a = (k * m) // n_slots
        b = ((k + 1) * m) // n_slots
        out.append(" ".join(tokens[a:b])[:60])
    return out


def map_translation_to_overrides(chunks: list[list[tuple[int, dict]]], translated: dict[int, str]) -> dict[str, str]:
    """Konversi hasil terjemahan {chunk_id: teks} menjadi dict caption_overrides {str(word_idx): teks}."""
    overrides: dict[str, str] = {}
    for cid, chunk in enumerate(chunks):
        raw = (translated.get(cid) or "").strip()
        if not raw:
            continue
        tokens = [t for t in raw.split() if t]
        if not tokens:
            continue
        mapped = _distribute_words(tokens, len(chunk))
        for (orig_idx, _), val in zip(chunk, mapped):
            overrides[str(orig_idx)] = val
    return overrides


def _extract_clip_words(words: list[dict], segments: list[tuple[float, float]]) -> list[tuple[int, dict]]:
    """Ambil kata-kata yang masuk di segmen klip secara terurut dan tanpa duplikat indeks."""
    seen: set[int] = set()
    picked: list[tuple[int, dict]] = []
    for seg_s, seg_e in segments:
        for idx, w in enumerate(words):
            if idx in seen:
                continue
            if w["e"] <= seg_s or w["s"] >= seg_e:
                continue
            if not (w.get("t") or "").strip():
                continue
            seen.add(idx)
            picked.append((idx, w))
    return picked


def _parse_translated_items(data) -> dict[int, str]:
    out: dict[int, str] = {}
    items = data.get("items") if isinstance(data, dict) else None
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            try:
                cid = int(it["id"])
            except (KeyError, TypeError, ValueError):
                continue
            txt = str(it.get("text") or "").strip()
            if txt:
                out[cid] = txt
    elif isinstance(items, dict):
        for k, v in items.items():
            if str(k).isdigit() and str(v or "").strip():
                out[int(k)] = str(v).strip()
    return out


def translate_clip_words(
    words: list[dict],
    segments: list[tuple[float, float]],
    target_lang: str,
    provider: str,
    model: str,
    key: str,
    job,
    hook_title: str | None = None,
) -> dict:
    """Terjemahkan subtitle (dan opsional judul hook) untuk satu klip.

    Mengembalikan {"overrides": {str(idx): str}, "hook_title": str|None, "translated_chunks": int}.
    """
    if target_lang not in TARGET_LANGUAGES:
        raise RuntimeError(f"Bahasa terjemahan tidak dikenal: {target_lang}")
    if not key:
        raise RuntimeError(f"API key {PROVIDERS[provider]['label']} belum diisi. Buka Pengaturan.")
    picked = _extract_clip_words(words, segments)
    if not picked:
        return {"overrides": {}, "hook_title": hook_title, "translated_chunks": 0}

    chunks = chunk_indexed_words(picked)
    lang_name = TARGET_LANGUAGES[target_lang]
    system = (
        f"Kamu penerjemah subtitle video pendek (TikTok, Reels, Shorts) ke {lang_name}.\n"
        "Aturan:\n"
        "- Terjemahkan setiap item sesuai konteks cerita keseluruhan agar natural, santai, dan enak dibaca cepat di layar HP.\n"
        "- Pertahankan jumlah item dan nomor id PERSIS sama (jangan menggabung, melewati, atau mengubah id).\n"
        "- Buat terjemahan ringkas dan langsung ke inti, jangan terlalu panjang.\n"
        "- Jika teks sudah dalam bahasa target, rapikan saja ejaannya secara alami.\n"
        "- Pertahankan nama orang, brand, game, atau istilah populer jika lebih natural.\n"
        'Balas HANYA JSON dengan format: {"items":[{"id":0,"text":"..."}],"title":"<judul terjemahan jika diminta>"}'
    )

    translated_map: dict[int, str] = {}
    new_title = hook_title

    for start_i in range(0, len(chunks), MAX_CHUNKS_PER_CALL):
        batch = chunks[start_i:start_i + MAX_CHUNKS_PER_CALL]
        lines = []
        for offset, ch in enumerate(batch):
            cid = start_i + offset
            phrase = " ".join((w.get("t") or "").strip() for _, w in ch)
            lines.append(f"[{cid}] {phrase}")
        title_line = (
            f"JUDUL HOOK ASLI (terjemahkan juga maksimal 60 karakter ke field \"title\"): {hook_title}\n\n"
            if start_i == 0 and hook_title and hook_title.strip()
            else ""
        )
        user = (
            f"Terjemahkan ke {lang_name}.\n"
            f"{title_line}"
            f"DAFTAR FRASA ({len(batch)} item):\n" + "\n".join(lines)
        )
        try:
            raw = chat(provider, model, key, system, user, job)
            data = parse_json(raw)
        except (AuthError, Cancelled):
            raise
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Terjemahan subtitle gagal: {e}") from None

        translated_map.update(_parse_translated_items(data))
        if start_i == 0 and hook_title and isinstance(data, dict):
            t = str(data.get("title") or "").strip()[:80]
            if t:
                new_title = t

    overrides = map_translation_to_overrides(chunks, translated_map)
    return {
        "overrides": overrides,
        "hook_title": new_title,
        "translated_chunks": len(translated_map),
    }
