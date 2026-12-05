-- Copy the Track 2 telemetry (ClickStack demo store, 48 h) from the public ClickHouse server
-- into our own ClickHouse, finalised into plain numbers per minute.
-- Source: sql-clickhouse.clickhouse.com, user demo, no password, table otel_v2.otel_traces_1m_v2
-- (columns: Timestamp, ServiceName, SpanName, StatusCode, count, avg__Duration,
--  max__Duration, quantile__Duration). Durations are in nanoseconds.
--
-- Transport: HTTPS (port 443) through url(), not remoteSecure (port 9440): the event network
-- blocks 9440. The public server finalises the aggregates and sends plain numbers.
-- Limits of the demo user: at most 10,000 result rows and 20 queries of the same shape per hour.
-- So the remote query returns ONE ROW PER SERIES with the minutes packed into arrays
-- (about 260 rows), and scripts/setup_db.py runs it once per 12-hour window
-- ({chunk_from}, {chunk_to}): 4 queries for the 48 hours. ARRAY JOIN unpacks the minutes here.

INSERT INTO oncall.telemetry_1m (stream, ts, service, operation, requests, errors, p50_ms, max_ms)
SELECT 'recorded' AS stream, m.1 AS ts, service, operation, m.2 AS requests, m.3 AS errors, m.4 AS p50_ms, m.5 AS max_ms
FROM url(
    concat('https://sql-clickhouse.clickhouse.com/?user=demo&query=', encodeURLComponent(concat(
        'SELECT service, operation, groupArray(ts) AS tss, groupArray(requests) AS r, groupArray(errors) AS e, ',
        'groupArray(p50_ms) AS p, groupArray(max_ms) AS x FROM (',
        'SELECT Timestamp AS ts, ServiceName AS service, SpanName AS operation, ',
        'toFloat64(sum(count)) AS requests, toFloat64(sumIf(count, StatusCode = \'Error\')) AS errors, ',
        'quantileTDigestMerge(0.5)(quantile__Duration) / 1e6 AS p50_ms, max(max__Duration) / 1e6 AS max_ms ',
        'FROM otel_v2.otel_traces_1m_v2 ',
        'WHERE Timestamp >= \'', toString({chunk_from:DateTime}), '\' AND Timestamp < \'', toString({chunk_to:DateTime}), '\' ',
        'GROUP BY Timestamp, ServiceName, SpanName) GROUP BY service, operation FORMAT TSV'))),
    'TSV',
    'service String, operation String, tss Array(DateTime), r Array(Float64), e Array(Float64), p Array(Float64), x Array(Float64)')
ARRAY JOIN arrayZip(tss, r, e, p, x) AS m;

-- Average order value, from the store's own checkout spans (app.order.amount is set on the checkout
-- PlaceOrder span, per the OpenTelemetry demo docs). Kept as small as possible: only checkout PlaceOrder
-- spans that carry an amount, only that attribute, aggregated on the server into ONE row.
-- Orders per minute do not need this query: they come from our own copy of the telemetry
-- (scripts/setup_db.py, step business). Parameter: none.
SELECT avg_order_amount, spans
FROM url(
    concat('https://sql-clickhouse.clickhouse.com/?user=demo&query=', encodeURLComponent(concat(
        'SELECT toFloat64(avg(toFloat64OrZero(SpanAttributes[\'app.order.amount\']))) AS avg_order_amount, ',
        'count() AS spans FROM otel_v2.otel_traces ',
        'WHERE ServiceName = \'checkout\' AND SpanName LIKE \'%PlaceOrder%\' ',
        'AND SpanAttributes[\'app.order.amount\'] != \'\' FORMAT TSV'))),
    'TSV',
    'avg_order_amount Float64, spans UInt64');

-- Sanity checks to run after loading.
-- 1) Size: services, series, time range.
SELECT uniqExact(service) AS services,
       uniqExact(service, operation) AS operations,
       min(ts) AS first_minute, max(ts) AS last_minute
FROM oncall.telemetry_1m WHERE stream = 'recorded';

-- 2) The known failure: when do payment errors happen? (the Track 2 brief: HTTP 500 at
--    checkout, traces lead to a full cache in the payment service)
SELECT toStartOfFifteenMinutes(ts) AS t, service, sum(errors) AS errors, sum(requests) AS requests,
       round(errors / requests, 3) AS error_rate
FROM oncall.telemetry_1m
WHERE stream = 'recorded' AND service IN ('payment', 'checkout')
GROUP BY t, service
HAVING errors > 0
ORDER BY t, service;
