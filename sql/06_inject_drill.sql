-- Fire drill injection: copy a window of the real recorded telemetry into a new stream
-- (named after the drill) and apply the sealed fault to it.
-- Strength meaning per metric:
--   p50_ms     multiplier on latency (4 = four times slower)
--   requests   multiplier on traffic (0.3 = 70% drop, 5 = flood)
--   error_rate share of requests that fail on top of normal (0.2 = 20% more fail)
-- shape 'step' starts at full strength; 'ramp' grows linearly over the duration.
-- operation '' = every operation of the service.
--
-- Parameters: drill_id String, window_from DateTime, window_to DateTime

INSERT INTO oncall.telemetry_1m (stream, ts, service, operation, requests, errors, p50_ms, max_ms)
WITH (SELECT tuple(service, operation, metric, shape, strength, start_ts, duration_min)
      FROM oncall.drills_sealed WHERE drill_id = {drill_id:String} LIMIT 1) AS spec
SELECT
    {drill_id:String} AS stream, ts, service, operation,
    if(hit AND spec.3 = 'requests', requests * f, requests)                                  AS requests_new,
    if(hit AND spec.3 = 'error_rate',
       least(requests_new, errors + requests_new * spec.5 * progress),
       if(hit AND spec.3 = 'requests', errors * f, errors))                                  AS errors_new,
    if(hit AND spec.3 = 'p50_ms', p50_ms * f, p50_ms)                                        AS p50_new,
    if(hit AND spec.3 = 'p50_ms', max_ms * f, max_ms)                                        AS max_new
FROM
(
    SELECT *,
           service = spec.1 AND (spec.2 = '' OR operation = spec.2)
               AND ts >= spec.6 AND ts < spec.6 + toIntervalMinute(spec.7)            AS hit,
           if(spec.4 = 'ramp',
              least(1., (dateDiff('second', spec.6, ts) + 60) / (60. * spec.7)), 1.)  AS progress,
           1 + (spec.5 - 1) * progress                                                AS f
    FROM oncall.telemetry_1m
    WHERE stream = 'recorded' AND ts >= {window_from:DateTime} AND ts <= {window_to:DateTime}
);
