"""Run a batch of random fire drills end to end and print the scoreboard.
Each drill: red agent injects a sealed fault -> blue team investigates -> referee scores.
Forecasts must already exist for the window (scripts/forecast_all.py with the same origin).

    python scripts/run_drills.py --origin "2026-10-24 00:31:00" --horizon 120 --n 10
"""
import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
from langfuse import get_client  # noqa: E402

from oncall import blue_team, db, red_team  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--origin", required=True)
p.add_argument("--horizon", type=int, default=120)
p.add_argument("--n", type=int, default=10)
p.add_argument("--cov", default="none")
a = p.parse_args()
window_from = datetime.fromisoformat(a.origin) + timedelta(minutes=1)
window_to = datetime.fromisoformat(a.origin) + timedelta(minutes=a.horizon)

lf = get_client()
dataset = "fire-drills"
try:
    lf.create_dataset(name=dataset)
except Exception:
    pass  # already exists

for i in range(a.n):
    drill = red_team.create_drill(window_from, window_to)
    result = blue_team.handle_incident(drill, window_from, a.cov)
    verdict = red_team.judge(drill, result.get("trace_id", ""))
    lf.create_dataset_item(dataset_name=dataset, input={"drill_id": drill},
                           expected_output={k: str(v) for k, v in verdict["sealed_answer"].items()},
                           metadata={"blue_trace_id": result.get("trace_id")})
    r = verdict["result"]
    print(f"{i + 1:>2} {drill}: caught={r['caught']} detect={r['minutes_to_detect']} min "
          f"service={'ok' if r['right_service'] else 'wrong'} metric={'ok' if r['right_metric'] else 'wrong'} "
          f"asked={r['stopped_to_ask']} false_alarms={r['false_alarms']} queries={result.get('queries')}")
lf.flush()

print(db.query("""
    SELECT count() AS drills, sum(caught) AS caught, round(median(minutes_to_detect), 1) AS median_detect_min,
           sum(right_service) AS right_service, sum(stopped_to_ask) AS stopped_to_ask, sum(false_alarms) AS false_alarms
    FROM oncall.referee FINAL"""))
