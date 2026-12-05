"""Create the tables and load the Track 2 telemetry, then the business constants.

    python scripts/setup_db.py                    # restore from the local Parquet backup if present, else telemetry
    python scripts/setup_db.py --step telemetry   # copy the 1-minute table from the public server, then back it up
    python scripts/setup_db.py --step restore     # reload the 1-minute table from data/ (no network)
    python scripts/setup_db.py --step business    # orders/min (local) + average order value (one small remote query)

The public server (sql-clickhouse.clickhouse.com, user demo) limits each user to 10,000 rows per query and
60,000 rows per hour. After the first successful copy, data/telemetry_1m_recorded.parquet is the source of
truth, so nothing depends on the public server again.
"""
import argparse
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
from oncall import db  # noqa: E402

BACKUP = ROOT / "data" / "telemetry_1m_recorded.parquet"
SOURCE_FROM = datetime(2026, 10, 22, 2, 30)   # the public sample covers 2026-10-22 02:31 .. 2026-10-24 02:31
SOURCE_TO = datetime(2026, 10, 24, 2, 32)
CHUNK = timedelta(hours=12)                   # one row per series per window: 5 small queries in all
COLUMNS = "stream, ts, service, operation, requests, errors, p50_ms, max_ms"
# Used only if the order-value query cannot run (quota). Clearly labelled in oncall.business.source.
AOV_ASSUMPTION = float(os.getenv("AVG_ORDER_AMOUNT_ASSUMPTION", "50.0"))


def schema():
    db.run_file("01_schema.sql")
    db.command("ALTER TABLE oncall.business ADD COLUMN IF NOT EXISTS source String DEFAULT 'measured'")


def summary():
    print(db.query("""SELECT uniqExact(service) AS services, uniqExact(service, operation) AS operations,
                             count() AS rows, min(ts) AS first_minute, max(ts) AS last_minute
                      FROM oncall.telemetry_1m WHERE stream = 'recorded'""")[0])


def backup():
    BACKUP.parent.mkdir(exist_ok=True)
    data = db.client().raw_query(f"SELECT {COLUMNS} FROM oncall.telemetry_1m WHERE stream = 'recorded' "
                                 "ORDER BY service, operation, ts", fmt="Parquet")
    BACKUP.write_bytes(data)
    print(f"backup written: {BACKUP} ({len(data) / 1e6:.2f} MB)")


def telemetry():
    schema()
    db.command("ALTER TABLE oncall.telemetry_1m DELETE WHERE stream = 'recorded' SETTINGS mutations_sync = 1")
    load = db.statements("02_load_public_data.sql")[0]
    t, n = SOURCE_FROM, 0
    while t < SOURCE_TO:
        db.command(load, {"chunk_from": t, "chunk_to": t + CHUNK})
        t, n = t + CHUNK, n + 1
        print(f"telemetry window {n} loaded (up to {t})", flush=True)
    summary()
    backup()


def restore():
    schema()
    db.command("ALTER TABLE oncall.telemetry_1m DELETE WHERE stream = 'recorded' SETTINGS mutations_sync = 1")
    db.client().raw_insert("oncall.telemetry_1m", column_names=[c.strip() for c in COLUMNS.split(",")],
                           insert_block=BACKUP.read_bytes(), fmt="Parquet")
    print(f"restored from {BACKUP}")
    summary()


def business():
    schema()
    # Orders per minute: successful checkout PlaceOrder calls in our own 1-minute telemetry (no network).
    opm = db.query("""SELECT sum(requests - errors) / uniqExact(ts) AS opm, any(operation) AS op
                      FROM oncall.telemetry_1m
                      WHERE stream = 'recorded' AND service = 'checkout' AND operation LIKE '%PlaceOrder%'""")[0]
    print(f"orders per minute (measured, local telemetry, {opm['op']}): {opm['opm']:.2f}")
    try:
        row = db.query(db.statements("02_load_public_data.sql")[1])[0]
        if not row["spans"] or row["avg_order_amount"] != row["avg_order_amount"]:  # 0 spans -> NaN
            raise LookupError("no checkout PlaceOrder spans with app.order.amount are visible to the demo user "
                              "(otel_v2.otel_traces returns no rows)")
        aov, source = row["avg_order_amount"], (f"measured: orders/min from local telemetry; average order from "
                                                f"{row['spans']} checkout PlaceOrder spans (app.order.amount)")
    except Exception as exc:  # quota, network or no data: a labelled assumption, never a silent number
        reason = "quota" if "QUOTA" in str(exc) else f"{type(exc).__name__}: {exc}"
        aov, source = AOV_ASSUMPTION, (f"orders/min measured from local telemetry; average order value is an "
                                       f"ASSUMPTION ({AOV_ASSUMPTION:g}, AVG_ORDER_AMOUNT_ASSUMPTION): remote "
                                       f"query skipped ({reason})")
    db.command("TRUNCATE TABLE oncall.business")
    db.insert("oncall.business", [[float(opm["opm"]), float(aov), source]],
              ["orders_per_min", "avg_order_amount", "source"])
    print(db.query("SELECT * FROM oncall.business")[0])


def checks():
    for stmt in db.statements("02_load_public_data.sql")[2:]:
        for row in db.query(stmt):
            print(row)


p = argparse.ArgumentParser()
p.add_argument("--step", choices=["auto", "telemetry", "restore", "business", "checks"], default="auto")
a = p.parse_args()
if a.step == "auto":
    restore() if BACKUP.exists() else telemetry()
    business()
    checks()
else:
    {"telemetry": telemetry, "restore": restore, "business": business, "checks": checks}[a.step]()
