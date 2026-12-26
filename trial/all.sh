O=$1; R=$(pwd)
for rep in 1 2 3; do for v in before881 gate gate-unlimited gate-switch nogate gate-38 gate-38-onequeue; do
  (cd "$O/$v" && rm -f turns.txt && uv run --no-sync python "$R/trial/count.py" "$R/trial/rate.py" $v 120 8 2>&1 | grep -E "RESULT|Error" | tail -3
   python - <<'P'
import json
rows=[json.loads(l) for l in open("turns.txt")][2:]
n=sum(r[1] for r in rows) or 1
print("TURNS", json.dumps({"n": n, "wall_ms": round(sum(r[0] for r in rows)/n*1e3,1), "held_ms": round(sum(r[3] for r in rows)/n*1e3,1), "idle_ms": round(sum(r[2] for r in rows)/n*1e3,1)}))
P
  )
done; done
