-- GreenShift storage. One file: greenshift.db.

-- TTL key/value cache used by Carbon and Curtailment adapters
CREATE TABLE IF NOT EXISTS cache (
    key       TEXT PRIMARY KEY,
    value     TEXT NOT NULL,           -- JSON-serialized
    stored_at REAL NOT NULL            -- unix ts; TTL checked at read time
);

-- Per-team monthly carbon allocation
CREATE TABLE IF NOT EXISTS budgets (
    team             TEXT PRIMARY KEY,
    allocated_g      REAL NOT NULL,
    period_start     TEXT NOT NULL,    -- ISO date
    period_end       TEXT NOT NULL
);

-- Running consumption per team in the current period
CREATE TABLE IF NOT EXISTS budget_ledger (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    team         TEXT NOT NULL,
    job_id       TEXT NOT NULL,
    consumed_g   REAL NOT NULL,
    at           TEXT NOT NULL         -- ISO datetime
);

CREATE INDEX IF NOT EXISTS idx_budget_ledger_team ON budget_ledger(team);

-- Immutable decision audit trail
CREATE TABLE IF NOT EXISTS decisions (
    job_id            TEXT PRIMARY KEY,
    team              TEXT NOT NULL,
    decided_at        TEXT NOT NULL,
    region            TEXT,
    start_time        TEXT,
    total_carbon_g    REAL,
    naive_estimate_g  REAL,
    mode              TEXT NOT NULL,
    payload           TEXT NOT NULL    -- full Decision JSON for replay
);

CREATE INDEX IF NOT EXISTS idx_decisions_team_time ON decisions(team, decided_at);

-- Static reference: 5 supported regions and their EIC/EmapsZone codes
CREATE TABLE IF NOT EXISTS regions (
    code            TEXT PRIMARY KEY,  -- DE, DK1, ES, RO, FR
    emaps_zone      TEXT NOT NULL,
    entsoe_eic      TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    lat             REAL NOT NULL,
    lng             REAL NOT NULL
);

-- Seed the 5 regions. Re-running init is idempotent.
INSERT OR IGNORE INTO regions (code, emaps_zone, entsoe_eic, display_name, lat, lng) VALUES
    ('DE',  'DE',     '10Y1001A1001A83F', 'Germany',     51.1657, 10.4515),
    ('DK1', 'DK-DK1', '10YDK-1--------W', 'Denmark West', 56.2639,  9.5018),
    ('ES',  'ES',     '10YES-REE------0', 'Spain',       40.4637, -3.7492),
    ('RO',  'RO',     '10YRO-TEL------P', 'Romania',     45.9432, 24.9668),
    ('FR',  'FR',     '10YFR-RTE------C', 'France',      46.6034,  1.8883);
