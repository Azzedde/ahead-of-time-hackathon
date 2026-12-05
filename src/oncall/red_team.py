"""The red agent turns a failure described in plain words into a sealed, injected fault.
The referee scores the blue team against the sealed answer. No LLM grades anything."""
import json
import random
import uuid
from datetime import timedelta

from langfuse import get_client, observe, propagate_attributes

from . import db, llm

METRICS = {"p50_ms": (2.0, 8.0), "error_rate": (0.05, 0.5), "requests": (0.1, 0.4)}


def catalogue():
    return db.query("""SELECT service, groupUniqArray(operation) AS operations FROM oncall.telemetry_1m
                       WHERE stream = 'recorded' GROUP BY service ORDER BY service""")


def _clamp(spec, window_from, window_to, services):
    """Keep the spec realistic and inside the replay window."""
    if spec.get("service") not in services:
        spec["service"] = random.choice(list(services))
    if spec.get("metric") not in METRICS:
        spec["metric"] = "p50_ms"
    lo, hi = METRICS[spec["metric"]]
    spec["strength"] = float(min(max(float(spec.get("strength", (lo + hi) / 2)), lo), hi))
    spec["shape"] = spec.get("shape") if spec.get("shape") in ("step", "ramp") else "step"
    spec["duration_min"] = int(min(max(int(spec.get("duration_min", 20)), 8), 40))
    latest_start = window_to - timedelta(minutes=spec["duration_min"] + 10)
    offset = int(spec.get("start_offset_min", random.randint(20, 60)))
    spec["start_ts"] = min(window_from + timedelta(minutes=max(offset, 15)), latest_start)
    if spec.get("operation") not in services[spec["service"]]:
        spec["operation"] = ""
    return spec


def create_drill(window_from, window_to, request_text=None):
    """request_text from a judge, or None for a random drill. Returns the drill id (the answer stays sealed)."""
    drill_id = "drill-" + str(uuid.uuid4())[:8]
    with propagate_attributes(session_id=drill_id, tags=["red-team"], trace_name="red agent"):
        return _create_drill(drill_id, window_from, window_to, request_text)


@observe(name="red agent")
def _create_drill(drill_id, window_from, window_to, request_text):
    services = {r["service"]: r["operations"] for r in catalogue()}
    if request_text:
        spec = llm.chat_json(
            "You are a chaos engineer. Turn the request into one fault on an online store's telemetry. "
            f"Services and operations: {json.dumps(services)}. "
            "Metrics: p50_ms (strength = latency multiplier 2-8), error_rate (strength = extra failing share 0.05-0.5), "
            "requests (strength = traffic multiplier 0.1-0.4 for a drop). Vary it: you may pick a 'ramp' to make it subtle. "
            "Return JSON: {\"service\", \"operation\" (or \"\" for all), \"metric\", \"shape\": \"step|ramp\", "
            "\"strength\", \"duration_min\", \"start_offset_min\"}.",
            request_text, model=llm.SMALL)
    else:
        metric = random.choice(list(METRICS))
        lo, hi = METRICS[metric]
        spec = {"service": random.choice(list(services)), "operation": "", "metric": metric,
                "shape": random.choice(["step", "ramp"]), "strength": random.uniform(lo, hi),
                "duration_min": random.randint(10, 30), "start_offset_min": random.randint(15, 60)}
    spec = _clamp(spec, window_from, window_to, services)
    db.insert("oncall.drills_sealed",
              [[drill_id, request_text or "random drill", spec["service"], spec["operation"], spec["metric"],
                spec["shape"], spec["strength"], spec["start_ts"], spec["duration_min"]]],
              ["drill_id", "requested_text", "service", "operation", "metric", "shape", "strength",
               "start_ts", "duration_min"])
    db.run_file("06_inject_drill.sql", {"drill_id": drill_id, "window_from": window_from, "window_to": window_to})
    return drill_id


def judge(drill_id, blue_trace_id):
    with propagate_attributes(session_id=drill_id, tags=["referee"], trace_name="referee"):
        return _judge(drill_id, blue_trace_id)


@observe(name="referee")
def _judge(drill_id, blue_trace_id):
    db.run_file("07_referee.sql", {"drill_id": drill_id})
    r = db.query("SELECT * FROM oncall.referee FINAL WHERE drill_id = {d:String}", {"d": drill_id})[0]
    truth = db.query("SELECT service, metric, start_ts FROM oncall.drills_sealed WHERE drill_id = {d:String}",
                     {"d": drill_id})[0]
    lf = get_client()
    for name in ("caught", "right_service", "right_metric", "stopped_to_ask"):
        lf.create_score(name=name, value=float(r[name]), trace_id=blue_trace_id, data_type="BOOLEAN")
    if r["minutes_to_detect"] is not None:
        lf.create_score(name="minutes_to_detect", value=float(r["minutes_to_detect"]), trace_id=blue_trace_id)
    lf.create_score(name="false_alarms", value=float(r["false_alarms"]), trace_id=blue_trace_id)
    return {"result": r, "sealed_answer": truth}
