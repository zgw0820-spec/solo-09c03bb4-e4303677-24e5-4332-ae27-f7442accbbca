#!/usr/bin/env bash
# Refresh the stress-test bench copy of account, then show what is in it.
#
#   ./examples/bench_refresh.sh                 # default http://127.0.0.1:8000
#   API=http://host:8000 ./examples/bench_refresh.sh
set -euo pipefail

API="${API:-http://127.0.0.1:8000}"

echo "== POST $API/bench/refresh"
curl -sS -X POST "$API/bench/refresh" \
  -H 'Content-Type: application/json' \
  -o /tmp/bench_refresh.json -w 'HTTP %{http_code} in %{time_total}s\n'
python3 -m json.tool /tmp/bench_refresh.json

echo
echo "== GET $API/bench"
curl -sS "$API/bench" -o /tmp/bench_status.json -w 'HTTP %{http_code} in %{time_total}s\n'
python3 - <<'PY'
import json
d = json.load(open('/tmp/bench_status.json'))
b = d.get('bench') or {}
print('bench table :', d['bench_table'])
print('exists      :', d['bench_exists'])
print('rows (est.) :', b.get('estimated_rows'))
print('columns     :', b.get('column_count'))
print('indexes     :', ', '.join(i['index_name'] for i in b.get('indexes', [])))
print('refreshing  :', d['refresh_in_progress'])
PY
