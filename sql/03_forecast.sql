-- Forecast every active series from SQL with Timestral, and store every forecast.
-- Needs the ClickHouse + model-server stack from github.com/ClickHouse/clickhouse-timeseries-ai
-- started with TIMESERIES_MODEL=timestral-209m (aiForecastMultivariate is its executable UDF).
--
-- One row per service x operation; its 3 metrics (requests, error_rate, p50_ms) are forecast
-- jointly as a multivariate target. Optional known-future covariate: planned deploys.
--
-- Parameters (clickhouse-client --param_x=... or clickhouse_connect parameters):
--   stream   String    'recorded' or a drill id
--   origin   DateTime  last observed minute
--   history  UInt32    minutes of context (e.g. 1440; the server allows up to 8192)
--   horizon  UInt32    minutes ahead (e.g. 60; the server allows up to 256)
--   cov      String    'none' or 'deploys'
--   min_rpm  Float64   skip near-empty series (average requests per minute below this)
--   model    String    label stored with each forecast, e.g. 'timestral-209m'

INSERT INTO oncall.forecasts
    (model, covariates, stream, service, operation, metric, origin, step_ts,
     q01, q05, q10, q50, q90, q95, q99)
SELECT
    {model:String}, {cov:String}, {stream:String}, service, operation,
    ['requests', 'error_rate', 'p50_ms'][k] AS metric,
    {origin:DateTime} AS origin,
    {origin:DateTime} + toIntervalMinute(step) AS step_ts,
    arrayFirst(x -> abs(x.level - 0.01) < 1e-9, fc[k][step].quantiles).value,
    arrayFirst(x -> abs(x.level - 0.05) < 1e-9, fc[k][step].quantiles).value,
    arrayFirst(x -> abs(x.level - 0.10) < 1e-9, fc[k][step].quantiles).value,
    arrayFirst(x -> abs(x.level - 0.50) < 1e-9, fc[k][step].quantiles).value,
    arrayFirst(x -> abs(x.level - 0.90) < 1e-9, fc[k][step].quantiles).value,
    arrayFirst(x -> abs(x.level - 0.95) < 1e-9, fc[k][step].quantiles).value,
    arrayFirst(x -> abs(x.level - 0.99) < 1e-9, fc[k][step].quantiles).value
FROM
(
    SELECT
        service, operation,
        aiForecastMultivariate(targets, {horizon:UInt32}, CAST([], 'Array(Array(Float64))'), future) AS fc
    FROM
    (
        SELECT
            s.service AS service, s.operation AS operation,
            arrayMap(i -> {origin:DateTime} - toIntervalMinute({history:UInt32} - 1 - i), range({history:UInt32})) AS grid,
            arrayMap(i -> {origin:DateTime} - toIntervalMinute({history:UInt32} - 1 - i),
                     range({history:UInt32} + {horizon:UInt32})) AS grid_future,
            [
                arrayMap(t -> s.m_req[t], grid),
                arrayMap(t -> s.m_err[t], grid),
                -- latency: carry the last seen value over empty minutes
                arrayReverseFill(x -> x > 0, arrayFill(x -> x > 0, arrayMap(t -> s.m_lat[t], grid)))
            ] AS targets,
            if({cov:String} = 'deploys',
               -- 1 during the 10 minutes after each planned deploy of this service
               [arrayMap(t -> toFloat64(arrayExists(dt -> t >= dt AND t < dt + 600, d.deploy_ts)), grid_future)],
               CAST([], 'Array(Array(Float64))')) AS future
        FROM
        (
            SELECT
                service, operation,
                CAST((groupArray(ts), groupArray(requests)), 'Map(DateTime, Float64)') AS m_req,
                CAST((groupArray(ts), groupArray(if(requests > 0, errors / requests, 0.))), 'Map(DateTime, Float64)') AS m_err,
                CAST((groupArray(ts), groupArray(p50_ms)), 'Map(DateTime, Float64)') AS m_lat
            FROM oncall.telemetry_1m
            WHERE stream = {stream:String}
              AND ts > {origin:DateTime} - toIntervalMinute({history:UInt32})
              AND ts <= {origin:DateTime}
            GROUP BY service, operation
            HAVING sum(requests) >= {min_rpm:Float64} * {history:UInt32}
        ) AS s
        LEFT JOIN
        (
            SELECT service, groupArray(toStartOfMinute(ts)) AS deploy_ts
            FROM oncall.deploys
            GROUP BY service
        ) AS d ON d.service = s.service
    )
)
-- Unpack by index (target k, step): ClickHouse 26.8's analyzer rejects two chained ARRAY JOINs over
-- the forecast arrays themselves ("Not found column __array_join_exp_1").
ARRAY JOIN arrayEnumerate(fc) AS k
ARRAY JOIN range(1, length(fc[1]) + 1) AS step
SETTINGS max_threads = 1, max_block_size = 16;
-- max_threads = 1: the demo model server runs one inference at a time and answers 429 otherwise.
