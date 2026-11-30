CREATE TABLE IF NOT EXISTS export_revisions (
  id           TEXT PRIMARY KEY,
  clip_id      TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
  snapshot     TEXT NOT NULL CHECK (json_valid(snapshot)),
  analysis     TEXT CHECK (json_valid(analysis)),
  analysis_key TEXT
);
CREATE INDEX IF NOT EXISTS export_clip ON export_revisions(clip_id, analysis_key);

CREATE TABLE IF NOT EXISTS export_jobs (
  id         TEXT PRIMARY KEY,
  revision   TEXT NOT NULL REFERENCES export_revisions(id) ON DELETE CASCADE,
  format     TEXT NOT NULL,
  resolution TEXT NOT NULL,
  status     TEXT NOT NULL CHECK (status IN ('queued','running','done','failed','cancelled')),
  attempt    INTEGER NOT NULL DEFAULT 1,
  output     TEXT,
  error      TEXT
);
CREATE INDEX IF NOT EXISTS export_revision ON export_jobs(revision);

UPDATE export_jobs
SET status='failed', error='Ekspor terputus saat aplikasi ditutup'
WHERE status IN ('queued','running');
