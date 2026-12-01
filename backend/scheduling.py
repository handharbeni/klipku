"""Local per-platform schedule assignment for rendered clips."""
import json
from datetime import datetime, timedelta, timezone

import db


def _utc_key(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_slot(schedules, platform, now_local=None, occupied=()):
    """Return the next unoccupied UTC slot from a platform's weekly schedule."""
    now_local = now_local or datetime.now().astimezone().replace(tzinfo=None)
    if now_local.tzinfo is not None:
        now_local = now_local.astimezone().replace(tzinfo=None)
    slots = []
    for slot in schedules.get(platform, []):
        try:
            day = int(slot["day"])
            at = datetime.strptime(slot["time"], "%H:%M").time()
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= day <= 6:
            slots.append((day, at))
    if not slots:
        return None

    occupied_keys = set()
    for value in occupied:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            occupied_keys.add(_utc_key(parsed))
        except (AttributeError, TypeError, ValueError):
            continue

    for offset in range(0, 371):
        date = now_local.date() + timedelta(days=offset)
        for day, at in sorted(slots):
            if date.weekday() != day:
                continue
            candidate = datetime.combine(date, at)
            if candidate <= now_local:
                continue
            key = _utc_key(candidate)
            if key not in occupied_keys:
                return key
    return None


def schedule_clip(clip_id):
    """Assign the next available slot for each configured platform, idempotently."""
    conn = db.conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        clip = conn.execute(
            "SELECT id, niche_id, status FROM clips WHERE id=?", (clip_id,),
        ).fetchone()
        if not clip:
            raise ValueError("Klip tidak ada")
        if clip["status"] != "done":
            raise ValueError("Klip harus berhasil dirender sebelum dijadwalkan")
        niche = conn.execute("SELECT platforms, schedules FROM niches WHERE id=?", (clip["niche_id"],)).fetchone()
        if not niche:
            raise ValueError("Niche klip tidak ditemukan")
        platforms = json.loads(niche["platforms"])
        schedules = json.loads(niche["schedules"])
        created = 0
        skipped = []
        for platform in platforms:
            existing = conn.execute(
                "SELECT id FROM scheduled_posts WHERE clip_id=? AND platform=?",
                (clip_id, platform),
            ).fetchone()
            if existing:
                continue
            occupied = [
                row[0] for row in conn.execute(
                    "SELECT scheduled_at FROM scheduled_posts WHERE platform=? AND status='scheduled'",
                    (platform,),
                )
            ]
            scheduled_at = next_slot(schedules, platform, occupied=occupied)
            if not scheduled_at:
                skipped.append(platform)
                continue
            ts = db.now()
            conn.execute(
                "INSERT INTO scheduled_posts(id, clip_id, niche_id, platform, scheduled_at, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (db.new_id(), clip_id, clip["niche_id"], platform, scheduled_at, ts, ts),
            )
            created += 1
        conn.commit()
        posts = db.all_(
            "SELECT id, platform, scheduled_at, status, published_at FROM scheduled_posts "
            "WHERE clip_id=? ORDER BY scheduled_at", (clip_id,),
        )
        return {"scheduled": created, "skipped": skipped, "posts": posts}
    except Exception:
        conn.rollback()
        raise


def schedule_session(session_id):
    """Schedule every rendered clip in stable rank order; safe to call again."""
    clips = db.all_(
        "SELECT id FROM clips WHERE session_id=? AND status='done' ORDER BY rank", (session_id,),
    )
    results = [schedule_clip(clip["id"]) for clip in clips]
    return {
        "scheduled": sum(item["scheduled"] for item in results),
        "skipped": sorted({platform for item in results for platform in item["skipped"]}),
    }
