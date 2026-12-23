#!/usr/bin/env bash
# Live acceptance commands to run on the user's Linux installation with
# already-installed local models. No model is downloaded or upgraded.
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "== 0. Confirm local approved models =="
python3 - <<'PY'
from backend.config import load_settings
from backend.intelligence.governance import approved_models
snap = approved_models(load_settings())
print("Resource mode:", snap["resource_mode"])
print("Approved installed models:", [m["model"] for m in snap["eligible"]])
print("Excluded:", [m["model"] for m in snap["excluded"]])
if not snap["eligible"]:
    raise SystemExit("BLOCKED: no approved local model installed; live inference cannot run.")
PY

echo "== 1. Start the real sidecar =="
./vortex serve --bind-host 127.0.0.1 --bind-port 8765 >/tmp/vortex-sidecar-live.log 2>&1 &
SIDECAR_PID=$!
trap 'kill "$SIDECAR_PID" 2>/dev/null || true' EXIT
for _ in $(seq 1 40); do
  if curl -fsS http://127.0.0.1:8765/api/health >/dev/null 2>&1; then break; fi
  sleep 0.5
done
curl -fsS http://127.0.0.1:8765/api/health >/dev/null

echo "== 2. Live verification over HTTP (real local models) =="
curl -fsS -X POST http://127.0.0.1:8765/api/intelligence/verify \
  -H 'Content-Type: application/json' \
  -d '{"objective":"Calculate 17 * 23 and state the result.","requires_verification":true}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d["record"]; print("status:", d["verification_status"], "support:", r["triangulation"]["evidence_support"]); print("models:", [(m["model"],m["role"],m["state"],m["unload_state"]) for m in r["models_consulted"]]); print("checks:", [(c["method"],c["outcome"]) for c in r["deterministic_checks"]]); print(d["answer"])'

echo "== 3. Full live suite and report =="
python3 scripts/verify_intelligence_live.py --report out/intelligence_live_report.json

echo "== 4. Recorded feedback (not automatic ground truth) =="
RECORD_ID=$(curl -fsS http://127.0.0.1:8765/api/intelligence/records | python3 -c 'import json,sys; print(json.load(sys.stdin)["records"][0]["id"])')
curl -fsS -X POST http://127.0.0.1:8765/api/intelligence/feedback \
  -H 'Content-Type: application/json' \
  -d "{\"record_id\":\"$RECORD_ID\",\"category\":\"correct_answer\"}"
echo
