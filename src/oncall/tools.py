"""Deterministic SQL tools. Math lives here, never in the LLM."""
import os

from . import db

FC_STREAM = os.getenv("FC_STREAM", "recorded")
LATENCY_ABANDON_SHARE = float(os.getenv("LATENCY_ABANDON_SHARE", "0.10"))  # stated assumption


def band_join(stream, cov):
    return f"""
    SELECT o.service AS service, o.operation AS operation, o.metric AS metric, o.ts AS ts, o.value AS value,
           b.q01 AS q01, b.q50 AS q50, b.q99 AS q99
    FROM oncall.telemetry_long AS o
    INNER JOIN (
        SELECT service, operation, metric, step_ts,
               argMax(q01, made_at) AS q01, argMax(q50, made_at) AS q50, argMax(q99, made_at) AS q99
        FROM oncall.forecasts WHERE stream = '{FC_STREAM}' AND covariates = '{cov}'
        GROUP BY service, operation, metric, step_ts) AS b
      ON b.service = o.service AND b.operation = o.operation AND b.metric = o.metric AND b.step_ts = o.ts
    WHERE o.stream = {{stream:String}}"""


def detect(stream, cov, since):
    return db.run_file("04_detect.sql", {"obs_stream": stream, "fc_stream": FC_STREAM, "cov": cov, "since": since})


def series_status(stream, service, at, cov="none", minutes=15):
    """Which series of this service are furthest outside their band, over the last minutes."""
    sql = f"""
    SELECT operation, metric, round(avg(value), 4) AS observed, round(avg(q50), 4) AS expected_q50,
           round(avg(q99), 4) AS upper_q99, round(avg(q01), 4) AS lower_q01,
           round(avg(value) / greatest(avg(q50), 1e-9), 2) AS ratio_to_expected,
           -- distance outside the q01-q99 band, in band widths (0 = inside); a flat 0-vs-0 series scores 0
           round(greatest(avg(value) - avg(q99), avg(q01) - avg(value), 0)
                 / greatest(avg(q99) - avg(q01), 0.1 * abs(avg(q50)), 1e-6), 2) AS band_widths_outside
    FROM ({band_join(stream, cov)})
    WHERE service = {{service:String}} AND ts > {{at:DateTime}} - toIntervalMinute({{m:UInt32}}) AND ts <= {{at:DateTime}}
    GROUP BY operation, metric
    ORDER BY band_widths_outside DESC, abs(log(greatest(ratio_to_expected, 1e-9))) DESC
    LIMIT 8"""
    return db.query(sql, {"stream": stream, "service": service, "at": at, "m": minutes})


def services_overview(stream, at, cov="none", minutes=15):
    """For every service, the share of its series outside the band right now (blast radius)."""
    sql = f"""
    SELECT service, round(avg(value > q99 OR (metric = 'requests' AND value < q01)), 3) AS share_outside,
           uniqExact(operation, metric) AS series
    FROM ({band_join(stream, cov)})
    WHERE ts > {{at:DateTime}} - toIntervalMinute({{m:UInt32}}) AND ts <= {{at:DateTime}}
    GROUP BY service ORDER BY share_outside DESC"""
    return db.query(sql, {"stream": stream, "at": at, "m": minutes})


def recent_deploys(service, at, hours=6):
    return db.query("""
        SELECT ts, service, version, planned FROM oncall.deploys
        WHERE service = {service:String} AND ts <= {at:DateTime} AND ts > {at:DateTime} - toIntervalHour({h:UInt32})
        ORDER BY ts DESC""", {"service": service, "at": at, "h": hours})


def track_record(service, cov="none"):
    """How often reality stayed inside this service's q01-q99 band on the recorded data (98% expected)."""
    sql = f"""
    SELECT round(avg(value >= q01 AND value <= q99), 3) AS coverage_98, count() AS points
    FROM ({band_join(FC_STREAM, cov)}) WHERE service = {{service:String}}"""
    rows = db.query(sql, {"stream": FC_STREAM, "service": service})
    return rows[0] if rows else {"coverage_98": None, "points": 0}


def impact(stream, service, metric, at, cov="none"):
    """Euros at risk per minute, from the store's own orders. Two ends of a range:
    'central' uses the excess over the median, 'conservative' the excess over the q99 band."""
    biz = db.query("SELECT argMax(orders_per_min, measured_at) AS opm, argMax(avg_order_amount, measured_at) AS aov FROM oncall.business")
    opm, aov = (biz[0]["opm"], biz[0]["aov"]) if biz else (0.0, 0.0)
    st = [r for r in series_status(stream, service, at, cov) if r["metric"] == metric]
    if not st:
        return {"eur_per_min_central": 0.0, "eur_per_min_conservative": 0.0, "basis": "no data"}
    r = st[0]
    obs, q50, q99, q01 = r["observed"], r["expected_q50"], r["upper_q99"], r["lower_q01"]
    if metric == "error_rate":
        central, conservative = max(obs - q50, 0), max(obs - q99, 0)
        basis = "extra share of failing requests"
    elif metric == "requests":
        central = max(q50 - obs, 0) / max(q50, 1e-9)
        conservative = max(q01 - obs, 0) / max(q50, 1e-9)
        basis = "share of normal traffic missing"
    else:
        central = LATENCY_ABANDON_SHARE * min(1.0, max(obs / max(q50, 1e-9) - 1, 0))
        conservative = LATENCY_ABANDON_SHARE * min(1.0, max(obs / max(q99, 1e-9) - 1, 0))
        basis = f"assumption: up to {LATENCY_ABANDON_SHARE:.0%} of checkouts abandoned when slow"
    eur = opm * aov
    return {"eur_per_min_central": round(eur * central, 2), "eur_per_min_conservative": round(eur * conservative, 2),
            "orders_per_min": round(opm, 2), "avg_order_amount": round(aov, 2), "basis": basis}


def verify(stream, service, after, cov="none"):
    """Reality checks the fix: first minute after `after` from which all series of the service
    stay inside their band for 3 minutes."""
    sql = f"""
    SELECT ts, max(value > q99 OR (metric = 'requests' AND value < q01)) AS any_outside
    FROM ({band_join(stream, cov)})
    WHERE service = {{service:String}} AND ts >= {{after:DateTime}}
    GROUP BY ts ORDER BY ts"""
    rows = db.query(sql, {"stream": stream, "service": service, "after": after})
    calm = 0
    for r in rows:
        calm = calm + 1 if not r["any_outside"] else 0
        if calm == 3:
            minutes = (r["ts"] - rows[0]["ts"]).total_seconds() / 60 - 2
            return {"back_in_band": True, "minutes": round(max(minutes, 0), 1)}
    return {"back_in_band": False, "minutes": None}


# Tool schemas for Mistral function calling (the investigator uses these).
TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "services_overview", "description": "Share of each service's series outside its Timestral band right now.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "series_status", "description": "The series of one service furthest from their forecast band.",
        "parameters": {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"]}}},
    {"type": "function", "function": {
        "name": "recent_deploys", "description": "Deploys of a service in the last hours.",
        "parameters": {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"]}}},
    {"type": "function", "function": {
        "name": "track_record", "description": "How reliable this service's forecast band has been (coverage of q01-q99).",
        "parameters": {"type": "object", "properties": {"service": {"type": "string"}}, "required": ["service"]}}},
]
