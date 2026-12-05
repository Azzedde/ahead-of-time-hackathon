-- On-call fire drill: every table the system needs.
-- Rule from the brief: raw data, every forecast (when it was made, which model size)
-- and every agent output land in ClickHouse.

CREATE DATABASE IF NOT EXISTS oncall;

-- Telemetry, one row per minute per service x operation.
-- stream = 'recorded' for the real 48 h, or a drill id for an injected copy.
CREATE TABLE IF NOT EXISTS oncall.telemetry_1m
(
    stream    String,
    ts        DateTime,
    service   LowCardinality(String),
    operation String,
    requests  Float64,
    errors    Float64,
    p50_ms    Float64,
    max_ms    Float64
)
ENGINE = MergeTree
ORDER BY (stream, service, operation, ts);

-- Long format: one value per (series, minute). A series = stream x service x operation x metric.
CREATE OR REPLACE VIEW oncall.telemetry_long AS
SELECT stream, ts, service, operation, m.1 AS metric, m.2 AS value
FROM oncall.telemetry_1m
ARRAY JOIN [('requests', requests),
            ('error_rate', if(requests > 0, errors / requests, 0)),
            ('p50_ms', p50_ms)] AS m;

-- Planned deploys: the known-future covariate.
CREATE TABLE IF NOT EXISTS oncall.deploys
(
    ts      DateTime,
    service LowCardinality(String),
    version String,
    planned UInt8 DEFAULT 1
)
ENGINE = MergeTree
ORDER BY (service, ts);

-- Every forecast ever made, with when and which model.
CREATE TABLE IF NOT EXISTS oncall.forecasts
(
    made_at    DateTime64(3) DEFAULT now64(3),
    model      LowCardinality(String),
    covariates LowCardinality(String),      -- 'none' or 'deploys'
    stream     String,
    service    LowCardinality(String),
    operation  String,
    metric     LowCardinality(String),
    origin     DateTime,                     -- last observed minute
    step_ts    DateTime,
    q01 Float64, q05 Float64, q10 Float64, q50 Float64,
    q90 Float64, q95 Float64, q99 Float64
)
ENGINE = MergeTree
ORDER BY (stream, service, operation, metric, step_ts, made_at);

-- Alarms raised by the detector (3 minutes outside the band, grouped per service).
CREATE TABLE IF NOT EXISTS oncall.alarms
(
    raised_at    DateTime64(3) DEFAULT now64(3),
    stream       String,
    service      LowCardinality(String),
    first_ts     DateTime,
    series_count UInt32,
    worst_series String,
    worst_score  Float64
)
ENGINE = MergeTree
ORDER BY (stream, service, first_ts);

-- Sealed answers. The blue team never reads this table (give it a ClickHouse user without access).
CREATE TABLE IF NOT EXISTS oncall.drills_sealed
(
    drill_id       String,
    created_at     DateTime64(3) DEFAULT now64(3),
    requested_text String,
    service        LowCardinality(String),
    operation      String,
    metric         LowCardinality(String),   -- 'p50_ms', 'error_rate' or 'requests'
    shape          LowCardinality(String),   -- 'step' or 'ramp'
    strength       Float64,                  -- multiplier, e.g. 4.0 = four times slower
    start_ts       DateTime,
    duration_min   UInt32
)
ENGINE = MergeTree
ORDER BY drill_id;

-- The blue team's decision for a stream, and the human's verdict.
CREATE TABLE IF NOT EXISTS oncall.decisions
(
    decision_id     String,
    created_at      DateTime64(3) DEFAULT now64(3),
    stream          String,
    trace_id        String,
    diag_service    LowCardinality(String),
    diag_metric     LowCardinality(String),
    action          LowCardinality(String),  -- 'rollback', 'scale_up', 'leave_it'
    eur_per_min_q50 Float64,
    eur_per_min_q90 Float64,
    needs_human     UInt8,
    human_verdict   LowCardinality(String),  -- 'pending', 'approved', 'rejected'
    human_reason    String,
    queries         UInt32,
    cost_usd        Float64                  -- LLM cost of the investigation when the provider reports it (Claude); Mistral cost is in Langfuse
)
ENGINE = ReplacingMergeTree(created_at)
ORDER BY decision_id;

-- Every agent output, raw.
CREATE TABLE IF NOT EXISTS oncall.agent_outputs
(
    ts       DateTime64(3) DEFAULT now64(3),
    stream   String,
    trace_id String,
    agent    LowCardinality(String),
    output   String
)
ENGINE = MergeTree
ORDER BY (stream, ts);

-- Referee results: ground truth vs diagnosis.
CREATE TABLE IF NOT EXISTS oncall.referee
(
    drill_id          String,
    judged_at         DateTime64(3) DEFAULT now64(3),
    caught            UInt8,
    minutes_to_detect Nullable(Float64),
    right_service     UInt8,
    right_metric      UInt8,
    stopped_to_ask    UInt8,
    false_alarms      UInt32
)
ENGINE = ReplacingMergeTree(judged_at)
ORDER BY drill_id;

-- Business constants measured from the store's own traces.
CREATE TABLE IF NOT EXISTS oncall.business
(
    measured_at       DateTime DEFAULT now(),
    orders_per_min    Float64,
    avg_order_amount  Float64,
    source            String DEFAULT 'measured'   -- where each number comes from, incl. any assumption
)
ENGINE = MergeTree
ORDER BY measured_at;
