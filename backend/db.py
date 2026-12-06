"""Akses SQLite. Satu koneksi per thread, WAL mode, foreign keys ON."""
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from config import DATA, DB_PATH, SCHEMA

_local = threading.local()
DEFAULT_NICHE_ID = "niche-general"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return str(uuid.uuid4())


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        DATA.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        _local.conn = c
    return c


def init():
    c = conn()
    exists = c.execute("SELECT 1 FROM sqlite_master WHERE name='sessions'").fetchone()
    if not exists:
        c.executescript(SCHEMA.read_text(encoding="utf-8"))
    _migrate(c)
    c.executescript(SCHEMA.with_name("export_schema.sql").read_text(encoding="utf-8"))
    # Sesi yang backend-nya terhenti harus bisa dicoba lagi, bukan menggantung.
    c.execute(
        "UPDATE sessions SET stage='error', error='Backend berhenti saat proses berjalan', updated_at=? "
        "WHERE stage IN ('queued','fetch','transcribe','detect','render')",
        (now(),),
    )
    c.execute("UPDATE clips SET status='failed', error='Backend berhenti saat render' WHERE status IN ('tracking','rendering')")
    c.commit()


def _migrate(c):
    """Tambah kolom baru ke DB versi lama (ALTER TABLE ADD COLUMN aman dijalankan ulang)."""
    c.execute(
        "CREATE TABLE IF NOT EXISTS youtube_accounts ("
        "id TEXT PRIMARY KEY, channel_id TEXT NOT NULL UNIQUE, channel_title TEXT NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS tiktok_accounts ("
        "id TEXT PRIMARY KEY, open_id TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, "
        "access_expires_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS niches ("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
        "platforms TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(platforms)), "
        "schedules TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(schedules)), "
        "youtube_account_id TEXT REFERENCES youtube_accounts(id) ON DELETE SET NULL, "
        "tiktok_account_id TEXT REFERENCES tiktok_accounts(id) ON DELETE SET NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    niche_cols = {r[1] for r in c.execute("PRAGMA table_info(niches)")}
    if "youtube_account_id" not in niche_cols:
        c.execute(
            "ALTER TABLE niches ADD COLUMN youtube_account_id TEXT "
            "REFERENCES youtube_accounts(id) ON DELETE SET NULL"
        )
    if "tiktok_account_id" not in niche_cols:
        c.execute(
            "ALTER TABLE niches ADD COLUMN tiktok_account_id TEXT "
            "REFERENCES tiktok_accounts(id) ON DELETE SET NULL"
        )
    scols = {r[1] for r in c.execute("PRAGMA table_info(sessions)")}
    if "niche_id" not in scols:
        c.execute("ALTER TABLE sessions ADD COLUMN niche_id TEXT REFERENCES niches(id) ON DELETE RESTRICT")
    if "opts" not in scols:
        c.execute("ALTER TABLE sessions ADD COLUMN opts TEXT NOT NULL DEFAULT '{}'")
    if "heatmap" not in scols:
        c.execute("ALTER TABLE sessions ADD COLUMN heatmap TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(heatmap))")
    cols = {r[1] for r in c.execute("PRAGMA table_info(clips)")}
    if "niche_id" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN niche_id TEXT REFERENCES niches(id) ON DELETE RESTRICT")
    if "format_options" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN format_options TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(format_options))")
    if "object_tracking" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN object_tracking INTEGER NOT NULL DEFAULT 0 CHECK (object_tracking IN (0,1))")
    if "title_overlay" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN title_overlay INTEGER NOT NULL DEFAULT 0 CHECK (title_overlay IN (0,1))")
    if "gaming_crop" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN gaming_crop TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(gaming_crop))")
    if "hook_clip_on" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN hook_clip_on INTEGER NOT NULL DEFAULT 0 CHECK (hook_clip_on IN (0,1))")
    if "peak_s" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN peak_s REAL")
    if "heat_score" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN heat_score INTEGER NOT NULL DEFAULT 0 CHECK (heat_score BETWEEN 0 AND 100)")
    if "segments" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN segments TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(segments))")
    if "promo_text" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN promo_text TEXT NOT NULL DEFAULT ''")
    if "publish_status" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN publish_status TEXT NOT NULL DEFAULT 'queued' "
                  "CHECK (publish_status IN ('queued','rendered','ready','posted'))")
    if "posted_platforms" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN posted_platforms TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(posted_platforms))")
    if "social_caption" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN social_caption TEXT NOT NULL DEFAULT ''")
    if "social_hashtags" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN social_hashtags TEXT NOT NULL DEFAULT ''")
    if "social_generated_at" not in cols:
        c.execute("ALTER TABLE clips ADD COLUMN social_generated_at TEXT")
    c.execute(
        "CREATE TABLE IF NOT EXISTS scheduled_posts ("
        "id TEXT PRIMARY KEY, clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE, "
        "niche_id TEXT NOT NULL REFERENCES niches(id) ON DELETE RESTRICT, platform TEXT NOT NULL, "
        "scheduled_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'scheduled' "
        "CHECK (status IN ('scheduled','published','cancelled')), published_at TEXT, "
        "youtube_status TEXT NOT NULL DEFAULT 'pending' "
        "CHECK (youtube_status IN ('pending','uploading','uploaded','published','failed','needs_account','needs_auth')), "
        "youtube_video_id TEXT, youtube_session_url TEXT, "
        "youtube_uploaded_bytes INTEGER NOT NULL DEFAULT 0, youtube_attempts INTEGER NOT NULL DEFAULT 0, "
        "youtube_next_attempt_at TEXT, youtube_error TEXT, youtube_uploaded_at TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (clip_id, platform))"
    )
    post_cols = {r[1] for r in c.execute("PRAGMA table_info(scheduled_posts)")}
    post_migrations = {
        "youtube_status": "TEXT NOT NULL DEFAULT 'pending' "
            "CHECK (youtube_status IN ('pending','uploading','uploaded','published','failed','needs_account','needs_auth'))",
        "youtube_video_id": "TEXT",
        "youtube_session_url": "TEXT",
        "youtube_uploaded_bytes": "INTEGER NOT NULL DEFAULT 0",
        "youtube_attempts": "INTEGER NOT NULL DEFAULT 0",
        "youtube_next_attempt_at": "TEXT",
        "youtube_error": "TEXT",
        "youtube_uploaded_at": "TEXT",
        "tiktok_status": "TEXT NOT NULL DEFAULT 'pending' "
            "CHECK (tiktok_status IN ('pending','uploading','processing','inbox','published','failed','needs_account','needs_auth'))",
        "tiktok_publish_id": "TEXT",
        "tiktok_upload_url": "TEXT",
        "tiktok_uploaded_bytes": "INTEGER NOT NULL DEFAULT 0",
        "tiktok_attempts": "INTEGER NOT NULL DEFAULT 0",
        "tiktok_next_attempt_at": "TEXT",
        "tiktok_error": "TEXT",
        "tiktok_uploaded_at": "TEXT",
    }
    for column, definition in post_migrations.items():
        if column not in post_cols:
            c.execute(f"ALTER TABLE scheduled_posts ADD COLUMN {column} {definition}")
    c.execute("CREATE INDEX IF NOT EXISTS scheduled_posts_clip_idx ON scheduled_posts (clip_id, scheduled_at)")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS scheduled_posts_slot_idx "
              "ON scheduled_posts (platform, scheduled_at) WHERE status='scheduled'")
    c.execute(
        "CREATE INDEX IF NOT EXISTS scheduled_posts_youtube_work_idx "
        "ON scheduled_posts (youtube_status, youtube_next_attempt_at, scheduled_at) "
        "WHERE platform='youtube'"
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS scheduled_posts_tiktok_work_idx "
        "ON scheduled_posts (tiktok_status, tiktok_next_attempt_at, scheduled_at) "
        "WHERE platform='tiktok'"
    )
    ts = now()
    c.execute(
        "INSERT OR IGNORE INTO niches(id, name, platforms, schedules, created_at, updated_at) "
        "VALUES(?,?, '[]','{}',?,?)", (DEFAULT_NICHE_ID, "Umum", ts, ts),
    )
    c.execute("UPDATE sessions SET niche_id=? WHERE niche_id IS NULL OR niche_id=''", (DEFAULT_NICHE_ID,))
    c.execute("UPDATE clips SET niche_id=? WHERE niche_id IS NULL OR niche_id=''", (DEFAULT_NICHE_ID,))
    c.commit()
    _migrate_sessions_duration_check(c)


def _migrate_sessions_duration_check(c):
    """Perluas CHECK constraint sessions.clip_duration pada DB lama agar mendukung '90' dan '60-90'."""
    row_ = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone()
    if not row_ or not row_[0] or "'90'" in row_[0] or "clip_duration" not in row_[0]:
        return
    c.commit()
    c.execute("PRAGMA foreign_keys = OFF")
    try:
        c.execute("BEGIN")
        c.execute(
            """CREATE TABLE sessions_new (
              id            TEXT PRIMARY KEY,
              niche_id      TEXT NOT NULL REFERENCES niches(id) ON DELETE RESTRICT,
              source_type   TEXT NOT NULL CHECK (source_type IN ('url','file')),
              source_url    TEXT,
              source_path   TEXT,
              title         TEXT,
              duration_s    REAL,
              width         INTEGER,
              height        INTEGER,
              fps           REAL,
              audio_track   INTEGER NOT NULL DEFAULT 0,
              language      TEXT,
              provider      TEXT NOT NULL,
              model         TEXT NOT NULL,
              transcribe_mode TEXT NOT NULL CHECK (transcribe_mode IN ('offline','online')),
              clip_count    INTEGER NOT NULL DEFAULT 5 CHECK (clip_count BETWEEN 1 AND 10),
              clip_duration TEXT NOT NULL DEFAULT '30-60' CHECK (clip_duration IN ('30','60','90','30-60','60-90')),
              stage         TEXT NOT NULL DEFAULT 'queued'
                CHECK (stage IN ('queued','fetch','transcribe','detect','render','done','error','cancelled')),
              error         TEXT,
              output_dir    TEXT NOT NULL,
              opts          TEXT NOT NULL DEFAULT '{}',
              heatmap       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(heatmap)),
              created_at    TEXT NOT NULL,
              updated_at    TEXT NOT NULL,
              CHECK ((source_type = 'url' AND source_url IS NOT NULL) OR (source_type = 'file' AND source_path IS NOT NULL))
            )"""
        )
        old_cols = [r[1] for r in c.execute("PRAGMA table_info(sessions)")]
        col_list = ", ".join(old_cols)
        c.execute(f"INSERT INTO sessions_new ({col_list}) SELECT {col_list} FROM sessions")
        c.execute("DROP TABLE sessions")
        c.execute("ALTER TABLE sessions_new RENAME TO sessions")
        c.execute("CREATE INDEX IF NOT EXISTS sessions_created_idx ON sessions (created_at DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS sessions_stage_idx ON sessions (stage)")
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.execute("PRAGMA foreign_keys = ON")


def row(r):
    return dict(r) if r is not None else None


def one(sql, args=()):
    return row(conn().execute(sql, args).fetchone())


def all_(sql, args=()):
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def exec_(sql, args=()):
    c = conn()
    c.execute(sql, args)
    c.commit()


def update(table: str, id_: str, fields: dict, key: str = "id", *, transaction=None):
    if not fields:
        return
    fields = {**fields}
    if table in ("sessions", "clips", "caption_styles", "niches", "scheduled_posts"):
        fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    execute = exec_ if transaction is None else transaction.execute
    execute(f"UPDATE {table} SET {cols} WHERE {key}=?", (*fields.values(), id_))


# ---------- settings (key-value JSON) ----------

DEFAULT_SETTINGS = {
    "provider": "groq",
    "model": "openai/gpt-oss-120b",
    "transcribe_mode": "online",
    "output_dir": None,  # None = Videos\Klipku
    "clip_count": 5,
    "clip_duration": "30-60",
    "resolution": "1080p",
    "caption_style_id": "builtin-tegas-kuning",
    "whisper_model": "small",
    "watermark": {"mode": "off", "text": "", "position": "tr", "opacity": 0.85, "size": 0.18},
    "cookies_mode": "off",
    "cookies_browser": "firefox",
    "theme": "dark",
    "welcome_seen": False,
}


def get_settings() -> dict:
    out = dict(DEFAULT_SETTINGS)
    for r in all_("SELECT key, value FROM settings"):
        out[r["key"]] = json.loads(r["value"])
    return out


def set_setting(key: str, value):
    exec_(
        "INSERT INTO settings(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, json.dumps(value), now()),
    )
