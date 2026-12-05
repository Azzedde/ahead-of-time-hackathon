-- Backtest on a held-out window: forecasts made at `origin` from history only,
-- compared with what really happened after it, and with two simple baselines:
--   naive           = the last observed value at the origin
--   seasonal naive  = the same minute one day earlier
-- Run 03_forecast.sql first with stream='recorded' and an origin a few hours before the end.
--
-- Parameters: origin DateTime, model String, cov String

WITH
fc AS
(
    SELECT service, operation, metric, step_ts,
           argMax(q01, made_at) AS q01, argMax(q10, made_at) AS q10, argMax(q50, made_at) AS q50,
           argMax(q90, made_at) AS q90, argMax(q99, made_at) AS q99
    FROM oncall.forecasts
    WHERE stream = 'recorded' AND origin = {origin:DateTime}
      AND model = {model:String} AND covariates = {cov:String}
    GROUP BY service, operation, metric, step_ts
),
obs AS (SELECT service, operation, metric, ts, value FROM oncall.telemetry_long WHERE stream = 'recorded')
SELECT
    f.metric                                                        AS metric,
    count()                                                         AS points,
    round(avg(abs(a.value - f.q50)), 4)                             AS mae_timestral,
    round(avg(abs(a.value - n.value)), 4)                           AS mae_naive,
    round(avg(abs(a.value - sn.value)), 4)                          AS mae_seasonal_naive,
    round(1 - mae_timestral / greatest(least(mae_naive, mae_seasonal_naive), 1e-12), 3) AS skill_vs_best_baseline,
    round(avg(a.value >= f.q10 AND a.value <= f.q90), 3)            AS coverage_80,
    round(avg(a.value >= f.q01 AND a.value <= f.q99), 3)            AS coverage_98,
    -- pinball loss at q10, q50, q90 (lower is better)
    round(avg(
        greatest(0.1 * (a.value - f.q10), (0.1 - 1) * (a.value - f.q10)) +
        greatest(0.5 * (a.value - f.q50), (0.5 - 1) * (a.value - f.q50)) +
        greatest(0.9 * (a.value - f.q90), (0.9 - 1) * (a.value - f.q90))) / 3, 4) AS pinball
FROM fc AS f
INNER JOIN obs AS a  ON a.service = f.service AND a.operation = f.operation AND a.metric = f.metric AND a.ts = f.step_ts
INNER JOIN obs AS n  ON n.service = f.service AND n.operation = f.operation AND n.metric = f.metric AND n.ts = {origin:DateTime}
INNER JOIN obs AS sn ON sn.service = f.service AND sn.operation = f.operation AND sn.metric = f.metric
                    AND sn.ts = f.step_ts - toIntervalDay(1)
GROUP BY metric
ORDER BY metric;
