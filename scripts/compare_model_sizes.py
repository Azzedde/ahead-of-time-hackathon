"""Timestral 5M vs 28M vs 209M on the same held-out window: speed and accuracy.
Runs the timestral Python package directly (CPU) on series pulled from ClickHouse, and stores
every forecast in oncall.forecasts with its model name, so 05_backtest.sql can score each size.

    python scripts/compare_model_sizes.py --origin "2026-10-24 00:31:00" --horizon 120 --sizes 5M 28M 209M
Then for each size:  clickhouse-client ... 05_backtest.sql with model='timestral-5m' etc.
"""
import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
from oncall import db  # noqa: E402
from timestral import TimestralForecaster  # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--origin", required=True)
p.add_argument("--history", type=int, default=1440)
p.add_argument("--horizon", type=int, default=120)
p.add_argument("--sizes", nargs="+", default=["5M", "28M", "209M"])
p.add_argument("--min-rpm", type=float, default=1.0)
a = p.parse_args()
origin = datetime.fromisoformat(a.origin)
METRICS = ["requests", "error_rate", "p50_ms"]
LEVELS = [0.01, 0.05, 0.1, 0.5, 0.9, 0.95, 0.99]

rows = db.query("""
    SELECT service, operation,
           arrayMap(t -> m_req[t], grid) AS req, arrayMap(t -> m_err[t], grid) AS err,
           arrayReverseFill(x -> x > 0, arrayFill(x -> x > 0, arrayMap(t -> m_lat[t], grid))) AS lat
    FROM (
        SELECT service, operation,
               arrayMap(i -> {o:DateTime} - toIntervalMinute({h:UInt32} - 1 - i), range({h:UInt32})) AS grid,
               CAST((groupArray(ts), groupArray(requests)), 'Map(DateTime, Float64)') AS m_req,
               CAST((groupArray(ts), groupArray(if(requests > 0, errors / requests, 0.))), 'Map(DateTime, Float64)') AS m_err,
               CAST((groupArray(ts), groupArray(p50_ms)), 'Map(DateTime, Float64)') AS m_lat
        FROM oncall.telemetry_1m
        WHERE stream = 'recorded' AND ts > {o:DateTime} - toIntervalMinute({h:UInt32}) AND ts <= {o:DateTime}
        GROUP BY service, operation HAVING sum(requests) >= {r:Float64} * {h:UInt32})""",
    {"o": origin, "h": a.history, "r": a.min_rpm})
context = np.array([[r["req"], r["err"], r["lat"]] for r in rows], dtype=np.float32)  # (series, 3 variates, time)
print(f"{len(rows)} service-operation pairs x 3 metrics")

for size in a.sizes:
    fc = TimestralForecaster.from_pretrained(f"mistralai/Timestral-{size}")
    t = time.perf_counter()
    out = fc.forecast(context, prediction_length=a.horizon)
    secs = time.perf_counter() - t
    q = out.quantiles.detach().cpu().numpy() if hasattr(out.quantiles, "detach") else np.asarray(out.quantiles)
    levels = [round(float(x), 2) for x in out.quantile_levels]
    idx = [levels.index(l) for l in LEVELS]
    model = f"timestral-{size.lower()}"
    batch = []
    for i, r in enumerate(rows):
        for v, metric in enumerate(METRICS):
            for s in range(a.horizon):
                qs = [float(q[i, v, s, j]) for j in idx]
                batch.append([model, "none", "recorded", r["service"], r["operation"], metric, origin,
                              origin + timedelta(minutes=s + 1), *qs])
    db.insert("oncall.forecasts", batch, ["model", "covariates", "stream", "service", "operation", "metric", "origin",
                                          "step_ts", "q01", "q05", "q10", "q50", "q90", "q95", "q99"])
    print(f"{model}: {secs:.2f} s for {context.shape[0] * 3} series ({1000 * secs / (context.shape[0] * 3):.1f} ms each)")
    for row in db.run_file("05_backtest.sql", {"origin": origin, "model": model, "cov": "none"}) or []:
        print("   ", row)
