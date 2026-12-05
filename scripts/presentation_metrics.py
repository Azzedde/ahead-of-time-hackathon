"""Measured metrics for the drills run in a time window -> printed table + data/metrics_<label>.json.

    python scripts/presentation_metrics.py --since 2026-12-05T16:00:00Z --label mistral

ClickHouse: oncall.drills_sealed + oncall.referee (caught, minutes to detect, right service/metric, stopped to ask).
Langfuse:   the drill's session (session id = drill id): models actually called, tokens, cost, investigation latency.
Nothing is estimated; a value that is missing is reported as null.
"""
import argparse
import base64
import json
import os
import statistics as st
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from oncall import db  # noqa: E402

EXCLUDED = {"drill-d71497ce"}  # demo-recording drill


def langfuse_session(session_id, since):
    host = (os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL")).rstrip("/")
    auth = base64.b64encode(f'{os.environ["LANGFUSE_PUBLIC_KEY"]}:{os.environ["LANGFUSE_SECRET_KEY"]}'.encode()).decode()
    out, cursor = [], None
    while True:
        q = {"sessionId": session_id, "fields": "core,basic,usage,model", "limit": 100, "fromStartTime": since}
        if cursor:
            q["cursor"] = cursor
        req = urllib.request.Request(f"{host}/api/public/v2/observations?{urllib.parse.urlencode(q)}",
                                     headers={"Authorization": f"Basic {auth}"})
        d = json.load(urllib.request.urlopen(req, timeout=60))
        out += d["data"]
        cursor = (d.get("meta") or {}).get("cursor")
        if not cursor or not d["data"]:
            return out


def seconds(o):
    if not o.get("endTime"):
        return None
    f = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))  # noqa: E731
    return (f(o["endTime"]) - f(o["startTime"])).total_seconds()


def pct(xs):
    return round(100 * sum(xs) / len(xs), 1) if xs else None


def med(xs):
    xs = [x for x in xs if x is not None]
    return round(st.median(xs), 2) if xs else None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--since", required=True, help="UTC ISO time; drills created after it are counted")
    p.add_argument("--label", default="run")
    a = p.parse_args()
    since_utc = datetime.fromisoformat(a.since.replace("Z", "+00:00")).astimezone(timezone.utc)
    rows = db.query("""
        SELECT d.drill_id AS drill_id, d.shape AS shape, d.service AS service, d.metric AS metric,
               round(d.strength, 3) AS strength, r.caught AS caught, r.minutes_to_detect AS minutes_to_detect,
               r.right_service AS right_service, r.right_metric AS right_metric, r.stopped_to_ask AS stopped_to_ask,
               r.false_alarms AS false_alarms
        FROM oncall.drills_sealed AS d INNER JOIN (SELECT * FROM oncall.referee FINAL) AS r USING drill_id
        WHERE toTimeZone(d.created_at, 'UTC') >= {since:DateTime64(3, 'UTC')}
        ORDER BY d.created_at""", {"since": since_utc})
    rows = [r for r in rows if r["drill_id"] not in EXCLUDED]
    for r in rows:
        obs = langfuse_session(r["drill_id"], since_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))
        gens = [o for o in obs if o.get("type") == "GENERATION"]
        inc = [o for o in obs if o.get("name") == "incident" and not o.get("parentObservationId")]
        r["models"] = sorted({o.get("model") for o in gens if o.get("model")})
        r["llm_calls"] = len(gens)
        r["tokens"] = sum(int((o.get("usageDetails") or {}).get("input", 0)) +
                          int((o.get("usageDetails") or {}).get("output", 0)) for o in gens)
        costs = [o.get("totalCost") for o in gens if o.get("totalCost") is not None]
        r["cost_usd"] = round(sum(costs), 4) if costs else None
        r["investigation_s"] = seconds(inc[0]) if inc else None
        if not inc:  # investigated from the chat: its cost lives in the LibreChat conversation's session, not here
            r["llm_calls"] = r["tokens"] = r["cost_usd"] = None

    def summary(rs):
        caught = [r for r in rs if r["caught"]]
        return {
            "drills": len(rs), "caught": f"{len(caught)} / {len(rs)}",
            "median_minutes_to_detect": med([r["minutes_to_detect"] for r in caught]),
            "minutes_to_detect_range": ([min(r["minutes_to_detect"] for r in caught),
                                         max(r["minutes_to_detect"] for r in caught)] if caught else None),
            "right_service_pct": pct([r["right_service"] for r in rs]),
            "right_metric_pct": pct([r["right_metric"] for r in rs]),
            "stopped_to_ask_pct": pct([r["stopped_to_ask"] for r in rs]),
            "false_alarms_total": sum(r["false_alarms"] for r in rs),
            "median_cost_usd": med([r["cost_usd"] for r in rs]),
            "median_tokens": med([r["tokens"] for r in rs if r["tokens"] is not None]),
            "median_investigation_s": med([r["investigation_s"] for r in rs]),
        }

    result = {"label": a.label, "since": a.since, "models_used": sorted({m for r in rows for m in r["models"]}),
              "all": summary(rows),
              "by_shape": {s: summary([r for r in rows if r["shape"] == s]) for s in sorted({r["shape"] for r in rows})},
              "drills": rows}
    out = ROOT / "data" / f"metrics_{a.label}.json"
    out.write_text(json.dumps(result, indent=2, default=str))

    print(f"\n{a.label}: drills since {a.since}  models: {', '.join(result['models_used']) or 'none recorded'}")
    print(f"{'drill':16s} {'shape':6s} {'service':16s} {'metric':10s} caught  min  svc  met  ask  "
          f"{'cost$':>7s} {'tokens':>7s} {'sec':>6s}")
    for r in rows:
        print(f"{r['drill_id']:16s} {r['shape']:6s} {r['service']:16s} {r['metric']:10s} {r['caught']:>6} "
              f"{r['minutes_to_detect'] if r['minutes_to_detect'] is not None else '-':>4} {r['right_service']:>4} "
              f"{r['right_metric']:>4} {r['stopped_to_ask']:>4} {r['cost_usd'] if r['cost_usd'] is not None else '-':>7} "
              f"{r['tokens'] if r['tokens'] is not None else '-':>7} {r['investigation_s'] if r['investigation_s'] is not None else '-':>6}")
    print("\n" + json.dumps({"all": result["all"], "by_shape": result["by_shape"]}, indent=2))
    print(f"\nsaved {out}")


if __name__ == "__main__":
    main()
