"""MCP server: the on-call system as tools for chat (LibreChat, or the On-call / Chaos agents of chat_bridge.py).

    python -m oncall.mcp_server            # streamable HTTP on http://127.0.0.1:8765/mcp

Reuses the existing logic only: tools.py (SQL math), blue_team.py (agents), red_team.py (drills, referee),
db.py and sql/. Every number in a result comes from SQL; the LLM never produces numbers here.

Tracing: each tool call is a Langfuse `tool` observation. When the caller sends
`x-langfuse-trace-id` / `x-langfuse-parent-id` (chat_bridge.py does), it nests under the caller's chat
turn; `x-session-id` (the chat conversation) becomes the Langfuse session. Without them, each call is
its own trace with the stream (drill id) as session.
"""
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from langfuse import get_client, propagate_attributes  # noqa: E402
from opentelemetry import context as otel_context  # noqa: E402
from mcp.server.mcpserver import Context, MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from oncall import blue_team, db, llm, red_team, tools  # noqa: E402

ORIGIN = datetime.fromisoformat(os.getenv("DEMO_ORIGIN", "2026-10-24 00:31:00"))
HORIZON = int(os.getenv("DEMO_HORIZON", "120"))
COV = os.getenv("DEMO_COV", "none")
WINDOW_FROM, WINDOW_TO = ORIGIN + timedelta(minutes=1), ORIGIN + timedelta(minutes=HORIZON)
MODEL = os.getenv("FORECAST_MODEL", "timestral-209m")
ACTIONS = ("rollback", "scale_up", "leave_it")

lf = get_client()
mcp = MCPServer(
    "oncall-firedrill",
    instructions="On-call tools for an online store. Telemetry and Timestral forecast bands live in ClickHouse. "
                 "Start with incident_brief. Numbers come only from these tools. approve_action needs the human's "
                 "explicit approval.")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)


# ------------------------------------------------------------------ helpers

def _headers(ctx):
    try:
        return {k.lower(): v for k, v in (ctx.headers or {}).items()}
    except Exception:
        return {}


@contextmanager
def traced(ctx, name, stream, inputs):
    """One Langfuse tool observation per call, linked to the caller's trace when it sends one."""
    h = _headers(ctx)
    # With a caller trace (the chat bridge), nest under it. Without one, start a true root from an empty
    # OpenTelemetry context: the MCP transport opens spans of its own that Langfuse does not export.
    kw, token = {}, None
    if h.get("x-langfuse-trace-id"):
        kw["trace_context"] = {"trace_id": h["x-langfuse-trace-id"]}
        if h.get("x-langfuse-parent-id"):
            kw["trace_context"]["parent_span_id"] = h["x-langfuse-parent-id"]
    else:
        token = otel_context.attach(otel_context.Context())
    db.reset_stats()
    llm.reset_stats()
    try:
        with lf.start_as_current_observation(as_type="tool", name=name, input=inputs, **kw) as obs, \
                propagate_attributes(session_id=h.get("x-session-id") or stream or None,
                                     metadata={"stream": stream or ""}, tags=["mcp"]):
            box = {}
            try:
                yield box
            except Exception as exc:
                obs.update(level="ERROR", status_message=f"{type(exc).__name__}: {exc}")
                raise
            usage = {"queries": db.stats["queries"], "query_ms": round(db.stats["seconds"] * 1000),
                     "llm_cost_usd": round(llm.stats["cost_usd"], 4), "llm_calls": llm.stats["calls"]}
            obs.update(output=box.get("result"), metadata=usage)
            if stream:
                _save(stream, "usage", {"tool": name, **usage})
    finally:
        if token is not None:
            otel_context.detach(token)
        lf.flush()


def _save(stream, agent, output):
    db.insert("oncall.agent_outputs",
              [[stream, lf.get_current_trace_id() or "", agent, json.dumps(output, default=str)]],
              ["stream", "trace_id", "agent", "output"])


def _latest(stream, agent):
    rows = db.query("""SELECT output FROM oncall.agent_outputs WHERE stream = {s:String} AND agent = {a:String}
                       ORDER BY ts DESC LIMIT 1""", {"s": stream, "a": agent})
    return json.loads(rows[0]["output"]) if rows else None


def _stream(stream):
    """Default stream: the most recent drill, else the recorded telemetry."""
    if stream:
        return stream
    rows = db.query("SELECT drill_id FROM oncall.drills_sealed ORDER BY created_at DESC LIMIT 1")
    return rows[0]["drill_id"] if rows else "recorded"


def _sql_evidence():
    return [{"sql": q["sql"][:1500], "params": q["params"], "ms": q["ms"]} for q in db.stats["log"]]


def _ts(v):
    """Naive wall-clock datetime (ClickHouse server time), whatever came in: str, aware or naive."""
    v = datetime.fromisoformat(v) if isinstance(v, str) else v
    return v.replace(tzinfo=None) if getattr(v, "tzinfo", None) else v


def _brief_or_fail(stream):
    brief = _latest(stream, "incident_brief")
    if not brief or brief.get("status") != "incident":
        raise ValueError(f"No open incident on stream {stream!r}: call incident_brief first.")
    return brief


# ------------------------------------------------------------------ tools

@mcp.tool(annotations=READ)
def incident_brief(ctx: Context, stream: str = "") -> dict:
    """First message an on-call engineer needs. Runs the SQL detector (3 minutes outside the Timestral
    q01-q99 band) on a stream (a drill id, or 'recorded'; empty = the latest drill) and returns: the service
    and metric, since when, normal range vs observed, recent deploys, blast radius across services, euros at
    risk per minute (range and how it was computed), the band's track record on this service, and the SQL used."""
    stream = _stream(stream)
    with traced(ctx, "incident_brief", stream, {"stream": stream}) as box:
        alarms = blue_team.watch(stream, COV, WINDOW_FROM) or []
        if alarms and not db.query("SELECT 1 FROM oncall.alarms WHERE stream = {s:String} LIMIT 1", {"s": stream}):
            db.insert("oncall.alarms", [[a["stream"], a["service"], a["first_ts"], a["series_count"],
                                         a["worst_series"], a["worst_score"]] for a in alarms],
                      ["stream", "service", "first_ts", "series_count", "worst_series", "worst_score"])
        if not alarms:
            box["result"] = {"stream": stream, "status": "normal",
                             "summary": f"No series outside its forecast band between {WINDOW_FROM} and {WINDOW_TO}.",
                             "sql": _sql_evidence()}
            _save(stream, "incident_brief", box["result"])
            return box["result"]
        first = min(alarms, key=lambda a: a["first_ts"])
        since = _ts(first["first_ts"])
        service, at = first["service"], since + timedelta(minutes=2)
        status = tools.series_status(stream, service, at, COV)
        # Headline = the series the detector flagged ("operation / metric"), not just the top of the list.
        op, _, met = (first.get("worst_series") or "").rpartition(" / ")
        worst = next((r for r in status if r["operation"] == op and r["metric"] == met), status[0] if status else {})
        metric = worst.get("metric", "p50_ms")
        imp = tools.impact(stream, service, metric, at, COV)
        record = tools.track_record(service, COV)
        box["result"] = {
            "stream": stream, "status": "incident", "now": str(at),
            "service": service, "operation": worst.get("operation"), "metric": metric,
            "since": str(since),
            "normal_range_q01_q99": [worst.get("lower_q01"), worst.get("upper_q99")],
            "expected_q50": worst.get("expected_q50"), "observed_15min_avg": worst.get("observed"),
            "ratio_to_expected": worst.get("ratio_to_expected"),
            "series_outside": status,
            "recent_deploys": tools.recent_deploys(service, at),
            "blast_radius": [r for r in tools.services_overview(stream, at, COV) if r["share_outside"] > 0],
            "other_alarms": [a for a in alarms if a is not first],
            "eur_at_risk_per_min": {"range": [imp["eur_per_min_conservative"], imp["eur_per_min_central"]], **imp,
                                    "how": "orders/min x average order (store's own checkout spans) x share affected; "
                                           "low end = excess over q99, high end = excess over the median"},
            "track_record": {**record, "meaning": "share of recorded minutes inside this service's q01-q99 band "
                                                  "(98% expected if the band is calibrated)"},
            "sql": _sql_evidence(),
        }
        _save(stream, "incident_brief", box["result"])
        return box["result"]


@mcp.tool(annotations=READ)
def investigate(ctx: Context, stream: str = "") -> dict:
    """The investigator agent (LLM with SQL tools only): the plan and the ranked root-cause hypothesis
    with its evidence, for the open incident on a stream. Call incident_brief first."""
    stream = _stream(stream)
    with traced(ctx, "investigate", stream, {"stream": stream}) as box:
        brief = _brief_or_fail(stream)
        alarms = [{"service": brief["service"], "first_ts": brief["since"], "worst_series":
                   f'{brief["operation"]} / {brief["metric"]}'}] + brief.get("other_alarms", [])
        at = _ts(brief["now"])
        plan = blue_team.plan(stream, alarms)
        hyp = blue_team.investigate(stream, alarms, at, COV)
        box["result"] = {"stream": stream, "plan": plan, "hypothesis": hyp,
                         "note": "Evidence items quote SQL tool results; the numbers are not model-generated."}
        return box["result"]


@mcp.tool(annotations=READ)
def options(ctx: Context, stream: str = "") -> dict:
    """Roll back / scale up / leave it, each with its euro range and why; the orchestrator's pick, the critic's
    verdict (needs_human = stop and ask), and drafts (ticket, message to the service team, status for support)."""
    stream = _stream(stream)
    with traced(ctx, "options", stream, {"stream": stream}) as box:
        brief = _brief_or_fail(stream)
        hyp = _latest(stream, "investigator") or {"service": brief["service"], "metric": brief["metric"],
                                                  "operation": brief["operation"], "evidence": []}
        at = _ts(brief["now"])
        imp, opts = blue_team.options(stream, hyp, at, COV)
        deploys = tools.recent_deploys(hyp.get("service", ""), at)
        decision = blue_team.decide(stream, hyp, opts, deploys)
        crit = blue_team.critique(stream, hyp, decision, COV)
        drafts = blue_team.draft(stream, hyp, decision, imp)
        box["result"] = {"stream": stream, "options": opts, "impact": imp, "recommended": decision,
                         "critic": {**crit, "say": "I'm not sure, you decide." if crit["needs_human"] else
                                    "Safe to proceed on the recommendation."},
                         "drafts": drafts, "sql": _sql_evidence()}
        _save(stream, "options", box["result"])
        return box["result"]


@mcp.tool(annotations=READ)
def band_series(ctx: Context, service: str, metric: str, stream: str = "", operation: str = "") -> dict:
    """Minute-by-minute observed value vs the Timestral band (q01, q50, q99) for one series, around the incident,
    compact enough to draw as a chart. metric: p50_ms, error_rate or requests. operation empty = the operation
    of this service furthest from its band."""
    stream = _stream(stream)
    with traced(ctx, "band_series", stream, {"stream": stream, "service": service, "metric": metric}) as box:
        brief = _latest(stream, "incident_brief") or {}
        at = _ts(brief.get("now")) if brief.get("now") else WINDOW_FROM + timedelta(minutes=30)
        if not operation:
            ranked = [r for r in tools.series_status(stream, service, at, COV) if r["metric"] == metric]
            operation = ranked[0]["operation"] if ranked else ""
        rows = db.query(f"""
            SELECT formatDateTime(ts, '%H:%i') AS t, round(value, 4) AS observed,
                   round(q01, 4) AS q01, round(q50, 4) AS q50, round(q99, 4) AS q99
            FROM ({tools.band_join(stream, COV)})
            WHERE service = {{service:String}} AND operation = {{op:String}} AND metric = {{metric:String}}
              AND ts BETWEEN {{a:DateTime}} AND {{b:DateTime}}
            ORDER BY ts""", {"stream": stream, "service": service, "op": operation, "metric": metric,
                             "a": max(WINDOW_FROM, at - timedelta(minutes=40)), "b": min(WINDOW_TO, at + timedelta(minutes=40))})
        box["result"] = {"stream": stream, "service": service, "operation": operation, "metric": metric,
                         "columns": ["t", "observed", "q01", "q50", "q99"],
                         "rows": [[r["t"], r["observed"], r["q01"], r["q50"], r["q99"]] for r in rows],
                         "alarm_since": brief.get("since")}
        return box["result"]


@mcp.tool()
def propose_action(ctx: Context, stream: str, action: str, reason: str) -> dict:
    """Store a proposed action (rollback, scale_up or leave_it) as PENDING in oncall.decisions and return its
    decision_id. Nothing is executed. A human must approve it with approve_action."""
    stream = _stream(stream)
    with traced(ctx, "propose_action", stream, {"stream": stream, "action": action, "reason": reason}) as box:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {ACTIONS}")
        brief = _brief_or_fail(stream)
        hyp = _latest(stream, "investigator") or {}
        opts = _latest(stream, "options") or {}
        imp = opts.get("impact") or {}
        needs_human = bool((opts.get("critic") or {}).get("needs_human", True))
        spent = db.query("""SELECT sum(JSONExtractFloat(output, 'llm_cost_usd')) AS usd,
                                   sum(JSONExtractUInt(output, 'queries')) AS q
                            FROM oncall.agent_outputs WHERE stream = {s:String} AND agent = 'usage'""", {"s": stream})[0]
        decision_id = "dec-" + os.urandom(4).hex()
        db.insert("oncall.decisions",
                  [[decision_id, stream, lf.get_current_trace_id() or "", hyp.get("service") or brief["service"],
                    hyp.get("metric") or brief["metric"], action, imp.get("eur_per_min_central", 0.0),
                    imp.get("eur_per_min_conservative", 0.0), int(needs_human), "pending", reason,
                    int(spent["q"] or 0), round(float(spent["usd"] or 0.0), 4)]],
                  ["decision_id", "stream", "trace_id", "diag_service", "diag_metric", "action", "eur_per_min_q50",
                   "eur_per_min_q90", "needs_human", "human_verdict", "human_reason", "queries", "cost_usd"])
        box["result"] = {"decision_id": decision_id, "status": "pending", "action": action, "stream": stream,
                         "needs_human": needs_human, "executed": False,
                         "next": "Waiting for the human: approve_action(decision_id, 'approved' or 'rejected', note)."}
        return box["result"]


@mcp.tool()
def approve_action(ctx: Context, decision_id: str, verdict: str, human_note: str = "") -> dict:
    """Record the human's verdict ('approved' or 'rejected') on a PENDING decision, log it as a Langfuse score,
    then verify against reality (back inside the band or not). Only call this when the human explicitly
    approved or rejected in their own message."""
    with traced(ctx, "approve_action", "", {"decision_id": decision_id, "verdict": verdict}) as box:
        if verdict not in ("approved", "rejected"):
            raise ValueError("verdict must be 'approved' or 'rejected'")
        rows = db.query("SELECT * FROM oncall.decisions FINAL WHERE decision_id = {d:String}", {"d": decision_id})
        if not rows:
            raise ValueError(f"unknown decision {decision_id}")
        dec = rows[0]
        if dec["human_verdict"] != "pending":
            raise ValueError(f"decision {decision_id} is already {dec['human_verdict']}")
        blue_team.human_verdict(decision_id, dec["trace_id"], verdict, human_note)
        result = {"decision_id": decision_id, "verdict": verdict, "action": dec["action"], "stream": dec["stream"]}
        if verdict == "approved":
            brief = _latest(dec["stream"], "incident_brief") or {}
            result["verification"] = tools.verify(dec["stream"], dec["diag_service"], _ts(brief.get("now", WINDOW_FROM)), COV)
            result["note"] = ("Replay: the action is not executed on a live store; verification reads the replayed "
                              "telemetry after the decision time.")
        box["result"] = result
        return result


@mcp.tool(annotations=READ)
def verify(ctx: Context, service: str, stream: str = "") -> dict:
    """Reality check: is this service back inside its forecast band (3 calm minutes in a row), and after how long."""
    stream = _stream(stream)
    with traced(ctx, "verify", stream, {"stream": stream, "service": service}) as box:
        brief = _latest(stream, "incident_brief") or {}
        box["result"] = {"stream": stream, "service": service,
                         **tools.verify(stream, service, _ts(brief.get("now", WINDOW_FROM)), COV)}
        return box["result"]


@mcp.tool()
def start_drill(ctx: Context, description: str) -> dict:
    """Red agent: turn a failure described in plain words (e.g. 'make checkout slow for 1 in 5 users') into a
    sealed fault injected into a replay of real telemetry. Returns only the drill id, never the answer."""
    with traced(ctx, "start_drill", "", {"description": description}) as box:
        drill_id = red_team.create_drill(WINDOW_FROM, WINDOW_TO, description)
        box["result"] = {"drill_id": drill_id, "window": [str(WINDOW_FROM), str(WINDOW_TO)],
                         "sealed": True, "next": "Ask the On-call agent: what's happening?"}
        return box["result"]


@mcp.tool(annotations=READ)
def referee(ctx: Context, drill_id: str) -> dict:
    """Open the sealed answer of a drill and score the on-call diagnosis field by field (SQL, no LLM):
    caught, minutes to detect, right service, right metric, stopped to ask, false alarms."""
    with traced(ctx, "referee", drill_id, {"drill_id": drill_id}) as box:
        dec = db.query("""SELECT trace_id FROM oncall.decisions FINAL WHERE stream = {s:String}
                          ORDER BY created_at DESC LIMIT 1""", {"s": drill_id})
        verdict = red_team.judge(drill_id, dec[0]["trace_id"] if dec else (lf.get_current_trace_id() or ""))
        diag = db.query("""SELECT diag_service, diag_metric, action, human_verdict FROM oncall.decisions FINAL
                           WHERE stream = {s:String} ORDER BY created_at DESC LIMIT 1""", {"s": drill_id})
        box["result"] = {"drill_id": drill_id, "score": verdict["result"], "sealed_answer": verdict["sealed_answer"],
                         "diagnosis": diag[0] if diag else None}
        return box["result"]


@mcp.tool(annotations=READ)
def evidence_board(ctx: Context) -> dict:
    """Measured numbers only: Timestral backtest vs naive baselines and band coverage on held-out data, model
    sizes compared, the drills scoreboard, false alarms, and LLM cost and queries per investigation."""
    with traced(ctx, "evidence_board", "", {}) as box:
        models = [r["model"] for r in db.query("""SELECT DISTINCT model FROM oncall.forecasts
                                                  WHERE stream = 'recorded' AND origin = {o:DateTime}""", {"o": ORIGIN})]
        backtest = {m: db.run_file("05_backtest.sql", {"origin": ORIGIN, "model": m, "cov": COV}) for m in models}
        box["result"] = {
            "forecast_origin": str(ORIGIN), "horizon_min": HORIZON,
            "backtest_by_model": backtest,
            "drills": db.query("""SELECT count() AS drills, sum(caught) AS caught,
                                         round(median(minutes_to_detect), 1) AS median_minutes_to_detect,
                                         sum(right_service) AS right_service, sum(right_metric) AS right_metric,
                                         sum(stopped_to_ask) AS stopped_to_ask, sum(false_alarms) AS false_alarms
                                  FROM oncall.referee FINAL"""),
            "recent_drills": db.query("""SELECT r.drill_id, caught, minutes_to_detect, right_service, right_metric,
                                                stopped_to_ask, false_alarms, s.requested_text
                                         FROM oncall.referee AS r FINAL
                                         LEFT JOIN oncall.drills_sealed AS s ON s.drill_id = r.drill_id
                                         ORDER BY judged_at DESC LIMIT 10"""),
            "per_investigation": db.query("""SELECT count() AS decisions, round(avg(queries), 1) AS avg_queries,
                                                    round(avg(cost_usd), 4) AS avg_llm_cost_usd,
                                                    countIf(human_verdict = 'approved') AS approved,
                                                    countIf(human_verdict = 'rejected') AS rejected
                                             FROM oncall.decisions FINAL"""),
        }
        return box["result"]


def main():
    mcp.run("streamable-http", host="127.0.0.1", port=int(os.getenv("MCP_PORT", "8765")))


if __name__ == "__main__":
    main()
