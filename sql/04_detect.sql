-- Detector: pure SQL, no model call.
-- Compares observed minutes with the latest stored forecast band and raises one alarm per
-- service when any of its series stays outside the band for 3 minutes in a row.
-- Direction: latency and error rate alarm only when too HIGH; requests alarm both ways
-- (a flood or a sudden drop).
--
-- Parameters:
--   obs_stream  String    where we observe ('recorded' or a drill id)
--   fc_stream   String    where the forecasts were made (usually 'recorded')
--   cov         String    which forecasts to use: 'none' or 'deploys'
--   since       DateTime  only look at minutes from here on
--
-- Persistence: "ROWS BETWEEN 2 PRECEDING" = 3 minutes. Use 0 PRECEDING to measure the
-- false alarms you would get without the rule.

WITH
band AS
(
    SELECT service, operation, metric, step_ts,
           argMax(q01, made_at) AS q01, argMax(q50, made_at) AS q50, argMax(q99, made_at) AS q99
    FROM oncall.forecasts
    WHERE stream = {fc_stream:String} AND covariates = {cov:String}
      AND step_ts >= {since:DateTime}
    GROUP BY service, operation, metric, step_ts
),
scored AS
(
    SELECT o.service AS service, o.operation AS operation, o.metric AS metric, o.ts AS ts,
           o.value AS value, b.q01 AS q01, b.q50 AS q50, b.q99 AS q99,
           greatest(
               (o.value - b.q50) / greatest(b.q99 - b.q50, 1e-9),
               if(o.metric = 'requests', (b.q50 - o.value) / greatest(b.q50 - b.q01, 1e-9), 0)
           ) AS score,
           score > 1 AS outside
    FROM oncall.telemetry_long AS o
    INNER JOIN band AS b
        ON b.service = o.service AND b.operation = o.operation
       AND b.metric = o.metric AND b.step_ts = o.ts
    WHERE o.stream = {obs_stream:String} AND o.ts >= {since:DateTime}
),
streaks AS
(
    SELECT *,
           sum(outside) OVER (PARTITION BY service, operation, metric ORDER BY ts
                              ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS run,
           count() OVER (PARTITION BY service, operation, metric ORDER BY ts
                         ROWS BETWEEN 2 PRECEDING AND CURRENT ROW) AS window_rows
    FROM scored
)
SELECT
    {obs_stream:String}                                AS stream,
    service,
    min(ts)                                            AS first_ts,
    uniqExact(operation, metric)                       AS series_count,
    argMax(concat(operation, ' / ', metric), score)    AS worst_series,
    round(max(score), 2)                               AS worst_score
FROM streaks
WHERE run = window_rows AND run >= 1 AND window_rows = 3
GROUP BY service
ORDER BY first_ts;
