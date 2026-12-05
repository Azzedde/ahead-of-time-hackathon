-- Referee: opens the sealed answer and compares it, field by field, with what the blue team did.
-- No LLM involved. Parameter: drill_id String

INSERT INTO oncall.referee (drill_id, caught, minutes_to_detect, right_service, right_metric, stopped_to_ask, false_alarms)
WITH
    (SELECT tuple(service, metric, start_ts) FROM oncall.drills_sealed WHERE drill_id = {drill_id:String} LIMIT 1) AS truth,
    (SELECT minOrNull(first_ts) FROM oncall.alarms
       WHERE stream = {drill_id:String} AND service = truth.1 AND first_ts >= truth.3) AS first_hit,
    (SELECT count() FROM oncall.alarms
       WHERE stream = {drill_id:String} AND service != truth.1) AS other_alarms,
    (SELECT tuple(argMax(diag_service, created_at), argMax(diag_metric, created_at), max(needs_human))
       FROM oncall.decisions WHERE stream = {drill_id:String}) AS dec
SELECT
    {drill_id:String},
    first_hit IS NOT NULL,
    if(first_hit IS NULL, NULL, dateDiff('second', truth.3, first_hit) / 60.),
    dec.1 = truth.1,
    dec.2 = truth.2,
    dec.3,
    other_alarms;
