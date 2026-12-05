"""Forecast every active series from SQL with Timestral and store the forecasts.

Example (origin = 2 hours before the end of the recorded 48 h, horizon 120 minutes):
    python scripts/forecast_all.py --origin "2026-10-24 00:31:00" --horizon 120
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
from oncall import db  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--stream", default="recorded")
p.add_argument("--origin", required=True, help="last observed minute, e.g. '2026-10-24 00:31:00'")
p.add_argument("--history", type=int, default=1440)
p.add_argument("--horizon", type=int, default=120)
p.add_argument("--cov", default="none", choices=["none", "deploys"])
p.add_argument("--min-rpm", type=float, default=1.0)
p.add_argument("--model", default="timestral-209m")
a = p.parse_args()

t = time.perf_counter()
db.run_file("03_forecast.sql", {"stream": a.stream, "origin": a.origin, "history": a.history,
                                "horizon": a.horizon, "cov": a.cov, "min_rpm": a.min_rpm, "model": a.model})
rows = db.query("""SELECT uniqExact(service, operation, metric) AS series, count() AS points
                   FROM oncall.forecasts WHERE stream = {s:String} AND origin = {o:DateTime} AND covariates = {c:String}""",
                {"s": a.stream, "o": a.origin, "c": a.cov})
print(f"{rows[0]['series']} series forecast, {rows[0]['points']} points stored, {time.perf_counter() - t:.1f} s")
