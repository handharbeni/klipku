from datetime import datetime, timezone
import json
import sqlite3

import scheduling


def test_next_slot_skips_occupied_time_and_uses_next_week():
    current = datetime(2026, 1, 5, 8, 0)  # Senin
    occupied = [datetime(2026, 1, 5, 9, 0).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]

    result = scheduling.next_slot({"youtube": [{"day": 0, "time": "09:00"}]},
                                  "youtube", now_local=current, occupied=occupied)

    local_result = datetime.fromisoformat(result).astimezone().replace(tzinfo=None)
    assert local_result == datetime(2026, 1, 12, 9, 0)


def test_next_slot_returns_none_without_configured_weekly_slot():
    assert scheduling.next_slot({}, "tiktok", now_local=datetime(2026, 1, 5, 8, 0)) is None


def test_schedule_clip_assigns_platform_slots_once(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript("""
        CREATE TABLE niches (id TEXT PRIMARY KEY, platforms TEXT, schedules TEXT);
        CREATE TABLE clips (id TEXT PRIMARY KEY, niche_id TEXT, status TEXT);
        CREATE TABLE scheduled_posts (
            id TEXT PRIMARY KEY, clip_id TEXT, niche_id TEXT, platform TEXT, scheduled_at TEXT,
            status TEXT DEFAULT 'scheduled', published_at TEXT, created_at TEXT, updated_at TEXT,
            UNIQUE(clip_id, platform)
        );
        CREATE UNIQUE INDEX post_slot_idx ON scheduled_posts(platform, scheduled_at) WHERE status='scheduled';
    """)
    connection.execute(
        "INSERT INTO niches VALUES(?,?,?)",
        ("niche-1", json.dumps(["youtube", "tiktok"]),
         json.dumps({"youtube": [{"day": 0, "time": "09:00"}],
                     "tiktok": [{"day": 2, "time": "18:00"}]})),
    )
    connection.execute("INSERT INTO clips VALUES(?,?,?)", ("clip-1", "niche-1", "done"))
    connection.commit()
    monkeypatch.setattr(scheduling.db, "conn", lambda: connection)

    first = scheduling.schedule_clip("clip-1")
    second = scheduling.schedule_clip("clip-1")

    assert first["scheduled"] == 2
    assert {post["platform"] for post in first["posts"]} == {"youtube", "tiktok"}
    assert second["scheduled"] == 0
    assert len(second["posts"]) == 2


def test_migrate_legacy_schema_adds_default_niche_and_schedule_tables():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
    connection.execute("CREATE TABLE clips (id TEXT PRIMARY KEY, status TEXT)")

    scheduling.db._migrate(connection)

    assert connection.execute(
        "SELECT id FROM niches WHERE id=?", (scheduling.db.DEFAULT_NICHE_ID,),
    ).fetchone()
    assert "niche_id" in {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
    assert "niche_id" in {row[1] for row in connection.execute("PRAGMA table_info(clips)")}
    assert "youtube_account_id" in {row[1] for row in connection.execute("PRAGMA table_info(niches)")}
    assert "tiktok_account_id" in {row[1] for row in connection.execute("PRAGMA table_info(niches)")}
    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduled_posts'",
    ).fetchone()
    assert "youtube_status" in {row[1] for row in connection.execute("PRAGMA table_info(scheduled_posts)")}
    assert "tiktok_status" in {row[1] for row in connection.execute("PRAGMA table_info(scheduled_posts)")}
    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tiktok_accounts'",
    ).fetchone()
    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='youtube_accounts'",
    ).fetchone()
