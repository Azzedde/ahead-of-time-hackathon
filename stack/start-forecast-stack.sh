#!/bin/sh
# Native (no Docker) start of github.com/ClickHouse/clickhouse-timeseries-ai with Timestral-209M.
# Same ports as its compose.yaml: model server 127.0.0.1:8091, ClickHouse HTTP 127.0.0.1:8125.
# (With Docker, use that repo's own compose.yaml instead.)
#
#   CHTS_REPO=/path/to/clickhouse-timeseries-ai stack/start-forecast-stack.sh   start both (logs in .data/logs)
#   stack/start-forecast-stack.sh stop                                         stop both
#
# Needs: a clone of clickhouse-timeseries-ai with its .venv installed (see its README), and a
# ClickHouse binary (CLICKHOUSE_BIN, default `clickhouse` on PATH).
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="${CHTS_REPO:-$ROOT/../clickhouse-timeseries-ai}"
CH="${CLICKHOUSE_BIN:-clickhouse}"
DATA="$ROOT/.data"
export TIMESERIES_MODEL=timestral-209m
export TIMESERIES_API_KEY=local-evaluation-only
export TIMESTRAL_REVISION=9874d252ab0aae16f7f7c999f98f98d6ad7d8365
export TIMESTRAL_DEVICE=cpu
export TIMESERIES_URL=http://127.0.0.1:8091
export HF_HOME="${HF_HOME:-$DATA/hf}"   # the first start downloads the pinned Timestral checkpoint here

if [ "$1" = "stop" ]; then
  pkill -f "server/serve.py --model" || true
  pkill -f "clickhouse server.*forecast-stack" || true
  exit 0
fi

mkdir -p "$DATA/logs" "$DATA/clickhouse" "$DATA/ch-scripts"

# UDF client: ClickHouse runs this file directly, so point it at the repo's udf.py with a known Python.
cat > "$DATA/ch-scripts/timeseries_udf" <<EOF
#!/bin/sh
exec "$REPO/.venv/bin/python" -I "$REPO/clickhouse/udf.py" "\$@"
EOF
chmod 755 "$DATA/ch-scripts/timeseries_udf"

# 1. Model server (first start downloads the pinned checkpoint).
if ! curl -s -o /dev/null http://127.0.0.1:8091/healthz; then
  (cd "$REPO" && TIMESERIES_HOST=127.0.0.1 nohup .venv/bin/python server/serve.py --model timestral-209m \
      > "$DATA/logs/model.log" 2>&1 &)
fi
printf 'waiting for model server'
until curl -s -o /dev/null http://127.0.0.1:8091/healthz; do
  pgrep -f "server/serve.py --model" >/dev/null || { echo ' model server died, see .data/logs/model.log'; tail -5 "$DATA/logs/model.log"; exit 1; }
  printf .; sleep 2
done; echo ' ok'

# 2. ClickHouse with the executable UDFs.
if ! curl -s -o /dev/null http://127.0.0.1:8125/ping; then
  (cd "$DATA/clickhouse" && nohup "$CH" server --log-file="$DATA/logs/clickhouse.log" \
      --errorlog-file="$DATA/logs/clickhouse.err.log" -- \
      --path="$DATA/clickhouse/" --http_port=8125 --tcp_port=9125 --listen_host=127.0.0.1 \
      --user_scripts_path="$DATA/ch-scripts/" \
      --user_defined_executable_functions_config="$REPO/clickhouse/functions.xml" \
      --display_name=forecast-stack > "$DATA/logs/clickhouse.out" 2>&1 &)
fi
printf 'waiting for ClickHouse'
n=0; until curl -s -o /dev/null http://127.0.0.1:8125/ping; do
  n=$((n+1)); [ $n -gt 60 ] && { echo ' ClickHouse did not start'; tail -5 "$DATA/logs/clickhouse.err.log"; exit 1; }
  printf .; sleep 1
done; echo ' ok'
"$CH" client --port 9125 --connect_timeout 5 --receive_timeout 60 --multiquery < "$REPO/clickhouse/helpers.sql"
echo "stack ready: model 127.0.0.1:8091, ClickHouse http://127.0.0.1:8125 (native 9125)"
