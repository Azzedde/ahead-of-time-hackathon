"""The blue team: on-call agents. The LLM (llm.py: Mistral or Claude) orchestrates; math stays in SQL tools."""
import json
import uuid
from datetime import timedelta

from langfuse import get_client, observe, propagate_attributes

from . import db, llm, tools

RISKY = {"rollback", "scale_up"}


def log_output(stream, agent, output):
    trace_id = get_client().get_current_trace_id() or ""
    db.insert("oncall.agent_outputs", [[stream, trace_id, agent, json.dumps(output, default=str)]],
              ["stream", "trace_id", "agent", "output"])


@observe(name="telemetry+forecast agents (SQL)")
def watch(stream, cov, since):
    alarms = tools.detect(stream, cov, since) or []
    log_output(stream, "detector", alarms)
    return alarms


@observe(name="orchestrator: plan")
def plan(stream, alarms):
    out = llm.chat_json(
        "You are the orchestrator of an on-call agent team for an online store. "
        "Agents: telemetry (SQL), forecast (Timestral bands), investigator (finds the cause), "
        "critic (checks facts, stops before risky actions), drafter (writes ticket and messages). "
        "Return JSON: {\"summary\": str, \"steps\": [{\"agent\": str, \"task\": str}]}. Max 5 steps.",
        f"Alarms (series outside their forecast band for 3+ minutes): {json.dumps(alarms, default=str)}")
    log_output(stream, "orchestrator_plan", out)
    return out


@observe(name="investigator")
def investigate(stream, alarms, at, cov):
    impl = {
        "services_overview": lambda: tools.services_overview(stream, at, cov),
        "series_status": lambda service: tools.series_status(stream, service, at, cov),
        "recent_deploys": lambda service: tools.recent_deploys(service, at),
        "track_record": lambda service: tools.track_record(service, cov),
    }
    out = llm.run_tools(
        "You investigate a production incident. Use the tools; never guess numbers. "
        "Find the service most likely at the root (not just the loudest), the metric that broke "
        "(one of: p50_ms, error_rate, requests) and the likely cause (deploy, dependency, load, resources). "
        "Answer in JSON only: {\"service\": str, \"operation\": str, \"metric\": str, "
        "\"cause\": str, \"evidence\": [str], \"confidence\": \"low|medium|high\"}.",
        f"Alarms: {json.dumps(alarms, default=str)}. Current time: {at}.",
        tools.TOOL_SCHEMAS, impl)
    log_output(stream, "investigator", out)
    return out


def options(stream, hyp, at, cov):
    """Three actions with their euro range. Code, not LLM."""
    imp = tools.impact(stream, hyp.get("service", ""), hyp.get("metric", "p50_ms"), at, cov)
    load_normal = all(r["ratio_to_expected"] < 1.3 for r in tools.series_status(stream, hyp.get("service", ""), at, cov)
                      if r["metric"] == "requests")
    return imp, [
        {"action": "rollback", "effect": "stops the loss if the last deploy is the cause",
         "eur_per_min_avoided": [imp["eur_per_min_conservative"], imp["eur_per_min_central"]]},
        {"action": "scale_up", "effect": "helps only if load is above normal" + (" (load is normal now)" if load_normal else ""),
         "eur_per_min_avoided": [0.0, 0.0] if load_normal else [imp["eur_per_min_conservative"], imp["eur_per_min_central"]]},
        {"action": "leave_it", "effect": "the loss continues",
         "eur_lost_per_30_min": [round(30 * imp["eur_per_min_conservative"], 2), round(30 * imp["eur_per_min_central"], 2)]},
    ]


@observe(name="orchestrator: decide")
def decide(stream, hyp, opts, deploys):
    out = llm.chat_json(
        "You are the orchestrator. Pick one action among the options, using only the numbers given. "
        "Rollback only makes sense if a recent deploy of that service exists. "
        "Return JSON: {\"action\": \"rollback|scale_up|leave_it\", \"reason\": str}.",
        f"Hypothesis: {json.dumps(hyp)}\nOptions: {json.dumps(opts)}\nRecent deploys: {json.dumps(deploys, default=str)}")
    log_output(stream, "orchestrator_decision", out)
    return out


@observe(name="critic")
def critique(stream, hyp, decision, cov):
    record = tools.track_record(hyp.get("service", ""), cov)
    evidence = len(hyp.get("evidence", []))
    reliable = (record.get("coverage_98") or 0) >= 0.9
    needs_human = decision.get("action") in RISKY or not reliable or evidence < 2
    out = {"band_coverage_98": record.get("coverage_98"), "evidence_items": evidence,
           "forecast_reliable_here": reliable, "needs_human": needs_human,
           "why": ("risky action" if decision.get("action") in RISKY else "") +
                  ("; band unreliable on this service" if not reliable else "") +
                  ("; thin evidence" if evidence < 2 else "")}
    log_output(stream, "critic", out)
    return out


@observe(name="drafter")
def draft(stream, hyp, decision, imp):
    out = llm.chat_json(
        "Write short, factual incident drafts. They go to a sandbox and wait for human approval. "
        "Return JSON: {\"ticket\": str, \"message_service_team\": str, \"message_support\": str}.",
        f"Diagnosis: {json.dumps(hyp)}\nProposed action: {json.dumps(decision)}\nImpact: {json.dumps(imp)}",
        model=llm.SMALL)
    log_output(stream, "drafter", out)
    return out


def handle_incident(stream, since, cov="none"):
    """Full blue-team run for one stream, grouped in Langfuse as one session per drill."""
    with propagate_attributes(session_id=stream, tags=["blue-team", cov], trace_name="incident"):
        return _incident(stream, since, cov)


@observe(name="incident")
def _incident(stream, since, cov):
    lf = get_client()
    db.reset_stats()
    llm.reset_stats()
    alarms = watch(stream, cov, since)
    if not alarms:
        return {"stream": stream, "alarms": [], "trace_id": lf.get_current_trace_id()}
    # Record the alarms (as the chat path does), so the referee can score "caught" and minutes to detect.
    if not db.query("SELECT 1 FROM oncall.alarms WHERE stream = {s:String} LIMIT 1", {"s": stream}):
        db.insert("oncall.alarms", [[a["stream"], a["service"], a["first_ts"], a["series_count"], a["worst_series"],
                                     a["worst_score"]] for a in alarms],
                  ["stream", "service", "first_ts", "series_count", "worst_series", "worst_score"])
    at = min(a["first_ts"] for a in alarms) + timedelta(minutes=2)
    the_plan = plan(stream, alarms)
    hyp = investigate(stream, alarms, at, cov)
    imp, opts = options(stream, hyp, at, cov)
    deploys = tools.recent_deploys(hyp.get("service", ""), at)
    decision = decide(stream, hyp, opts, deploys)
    crit = critique(stream, hyp, decision, cov)
    drafts = draft(stream, hyp, decision, imp)
    decision_id = str(uuid.uuid4())[:8]
    trace_id = lf.get_current_trace_id() or ""
    db.insert("oncall.decisions", [[decision_id, stream, trace_id, hyp.get("service", ""), hyp.get("metric", ""),
                                    decision.get("action", "leave_it"), imp["eur_per_min_central"],
                                    imp["eur_per_min_conservative"], int(crit["needs_human"]),
                                    "pending", "", db.stats["queries"], round(llm.stats["cost_usd"], 4)]],
              ["decision_id", "stream", "trace_id", "diag_service", "diag_metric", "action", "eur_per_min_q50",
               "eur_per_min_q90", "needs_human", "human_verdict", "human_reason", "queries", "cost_usd"])
    return {"stream": stream, "decision_id": decision_id, "trace_id": trace_id, "at": at, "alarms": alarms,
            "plan": the_plan, "hypothesis": hyp, "impact": imp, "options": opts, "decision": decision,
            "critic": crit, "drafts": drafts, "queries": db.stats["queries"],
            "query_seconds": round(db.stats["seconds"], 2)}


def human_verdict(decision_id, trace_id, verdict, reason=""):
    """The human approves or rejects. Logged in ClickHouse and as a Langfuse score."""
    row = db.query("SELECT * FROM oncall.decisions FINAL WHERE decision_id = {d:String}", {"d": decision_id})[0]
    row.update({"human_verdict": verdict, "human_reason": reason})
    row.pop("created_at", None)
    db.insert("oncall.decisions", [list(row.values())], list(row.keys()))
    get_client().create_score(name="human_verdict", value=verdict, trace_id=trace_id, data_type="CATEGORICAL",
                              comment=reason or None)
