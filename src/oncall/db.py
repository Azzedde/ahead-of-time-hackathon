"""ClickHouse access. Counts queries and time so we can show 'queries per investigation'."""
import os
import re
import time
from pathlib import Path

import clickhouse_connect

SQL_DIR = Path(__file__).resolve().parents[2] / "sql"

_client = None
stats = {"queries": 0, "seconds": 0.0, "log": []}  # log: the SQL run since reset_stats()


def client():
    global _client
    if _client is None:
        _client = clickhouse_connect.get_client(
            host=os.getenv("CLICKHOUSE_HOST", "localhost"),
            port=int(os.getenv("CLICKHOUSE_PORT", "8125")),
            username=os.getenv("CLICKHOUSE_USER", "default"),
            password=os.getenv("CLICKHOUSE_PASSWORD", ""),
            secure=os.getenv("CLICKHOUSE_SECURE", "0") == "1",
            # long forecasts: the model server can take minutes for hundreds of series
            send_receive_timeout=int(os.getenv("CLICKHOUSE_TIMEOUT", "900")),
        )
    return _client


def reset_stats():
    stats["queries"], stats["seconds"], stats["log"] = 0, 0.0, []


def _log(sql, params, seconds):
    body = "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--")).strip()
    stats["log"].append({"sql": body, "params": {k: str(v) for k, v in (params or {}).items()},
                         "ms": round(seconds * 1000, 1)})


def query(sql, params=None):
    """Run a SELECT and return a list of dicts."""
    t = time.perf_counter()
    res = client().query(sql, parameters=params or {})
    dt = time.perf_counter() - t
    stats["queries"] += 1
    stats["seconds"] += dt
    _log(sql, params, dt)
    return [dict(zip(res.column_names, row)) for row in res.result_rows]


def command(sql, params=None):
    t = time.perf_counter()
    client().command(sql, parameters=params or {})
    dt = time.perf_counter() - t
    stats["queries"] += 1
    stats["seconds"] += dt
    _log(sql, params, dt)


def insert(table, rows, columns):
    client().insert(table, rows, column_names=columns)


def statements(name):
    """Split a .sql file from sql/ into statements (comments kept out)."""
    text = (SQL_DIR / name).read_text()
    out = []
    for stmt in re.split(r";\s*\n", text):
        body = "\n".join(l for l in stmt.splitlines() if not l.strip().startswith("--")).strip()
        if body:
            out.append(stmt.strip().rstrip(";"))
    return out


def run_file(name, params=None):
    """Run every statement of a file; return the rows of the last SELECT, if any."""
    rows = None
    for stmt in statements(name):
        head = "\n".join(l for l in stmt.splitlines() if not l.strip().startswith("--")).lstrip().upper()
        if head.startswith(("SELECT", "WITH")):
            rows = query(stmt, params)
        else:
            command(stmt, params)
    return rows
