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

-- Static reference: 5 supported regions, EIC/EmapsZone, AWS/Azure mappings
CREATE TABLE IF NOT EXISTS regions (
    code            TEXT PRIMARY KEY,  -- DE, DK1, ES, RO, FR
    emaps_zone      TEXT NOT NULL,
    entsoe_eic      TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    lat             REAL NOT NULL,
    lng             REAL NOT NULL,
    aws_region      TEXT,
    azure_region    TEXT
);

-- Seed the 6 regions. Re-running init is idempotent.
-- Lat/lng are capital-city coords (matches integration spec §1).
-- DK1 maps to eu-north-1/swedencentral (Nordic grid proxy — DK1 has no direct cloud region).
-- RO maps to eu-central-1/germanywestcentral (no Romanian cloud region; Frankfurt is closest by latency).
-- GB is the UK demo zone, served by the no-auth UK Carbon Intensity API (NESO).
INSERT OR IGNORE INTO regions
    (code, emaps_zone, entsoe_eic, display_name, lat, lng, aws_region, azure_region) VALUES
    ('DE',  'DE',     '10Y1001A1001A83F', 'Germany',       52.52, 13.40, 'eu-central-1', 'germanywestcentral'),
    ('DK1', 'DK-DK1', '10YDK-1--------W', 'Denmark West',  56.16, 10.20, 'eu-north-1',   'swedencentral'),
    ('ES',  'ES',     '10YES-REE------0', 'Spain',         40.42, -3.70, 'eu-south-2',   'spaincentral'),
    ('RO',  'RO',     '10YRO-TEL------P', 'Romania',       44.43, 26.10, 'eu-central-1', 'germanywestcentral'),
    ('FR',  'FR',     '10YFR-RTE------C', 'France',        48.85,  2.35, 'eu-west-3',    'francecentral'),
    ('GB',  'GB',     '10YGB----------A', 'Great Britain', 51.51, -0.13, 'eu-west-2',    'uksouth');
