import pathlib, subprocess, sys
root, out = pathlib.Path.cwd(), pathlib.Path(sys.argv[1])
def sh(*a, cwd=root): subprocess.run(a, cwd=cwd, check=True)
W = "client/shared/core/src/teamup_core/_write_turns.py"; G = "server/src/teamup_server/request_slots.py"
def sub(d, f, a, b):
    p = d / f; s = p.read_text(encoding="utf-8"); assert s.count(a) == 1, a
    p.write_text(s.replace(a, b), encoding="utf-8", newline="\n")
def barge(d):
    p = d / W; s = p.read_text(encoding="utf-8"); i = s.index("class WriteTurns")
    p.write_text(s[:i] + '''import threading, time
class WriteTurns:
    def __init__(self):
        self._lock = threading.Lock(); self._stopped = False; self._queue = []
    def acquire(self, timeout=None):
        return self._lock.acquire(timeout=-1 if timeout is None else max(timeout, 0))
    def release(self): self._lock.release()
    def locked(self): return self._lock.locked()
    def stop(self): self._stopped = True
''', encoding="utf-8", newline="\n")
def nogate(d): sub(d, G, '        if scope["type"] != "http":\n', '        if True:\n')
def probe(d):
    sub(d, W, "                waiting.granted = True\n", "                waiting.granted = True\n                waiting.at = time.perf_counter()\n")
    sub(d, W, '__slots__ = ("decided", "granted")', '__slots__ = ("at", "decided", "granted")')
    sub(d, W, "from threading import Lock\n", "from threading import Lock\nimport json, os, time, pathlib\nGAPS = []\nLAST = [0.0, 0.0]\n")
    sub(d, W, "        return self._leave(waiting)\n\n", '''        got = self._leave(waiting)
        if got:
            GAPS.append(time.perf_counter() - waiting.at)
            if len(GAPS) % 200 == 0:
                g = sorted(GAPS)
                print("PROBE", json.dumps({"handed": len(g), "gap_ms_mean": round(sum(g)/len(g)*1e3, 2), "p50": round(g[len(g)//2]*1e3, 2), "p95": round(g[len(g)*95//100]*1e3, 2), "sum_s": round(sum(g), 2), "over_s": round(time.perf_counter() - LAST[0], 1)}), file=open(pathlib.Path(__file__).parents[5] / "probe.txt", "a"), flush=True)
        return got

''')
    sub(d, W, "        self._queue: deque[_Waiting] = deque()\n", "        self._queue: deque[_Waiting] = deque()\n        LAST[0] = time.perf_counter()\n")
def switch(d):
    p = d / "server/src/teamup_server/gateway.py"
    p.write_text(p.read_text(encoding="utf-8") + "\nimport sys as _s\n_s.setswitchinterval(0.0002)\n", encoding="utf-8", newline="\n")
def wide(d): sub(d, G, "Limits(slots=30, kind_slots=22, queue=2_000)", "Limits(slots=38, kind_slots=38, queue=2_000)")
def fix(d): sh("git", "apply", str(root / "trial/fix.patch"), cwd=d)
def limits(new):
    return lambda d: sub(d, G, "Limits(slots=30, kind_slots=22, queue=2_000)", new)
unlimited = limits("Limits(slots=100_000, kind_slots=100_000, queue=2_000)")
wide = limits("Limits(slots=38, kind_slots=38, queue=2_000)")
def onequeue(d):
    wide(d)
    sub(d, G, "{True: deque(), False: deque()}", "dict.fromkeys((True, False), deque())")
def patient(d):  # No refusals, so that all variants do the same work.
    sub(d, G, "LONGEST_SECONDS = 9.0", "LONGEST_SECONDS = 90.0"); sub(d, G, "QUEUE_SECONDS = 4.0", "QUEUE_SECONDS = 90.0")
F = "07722efc"
V = {"before881": ("4a15e76d^1", []), "nogate": (F, [fix, patient, nogate]), "gate": (F, [fix, patient]), "gate-unlimited": (F, [fix, patient, unlimited]),
     "gate-switch": (F, [fix, patient, switch]), "gate-38": (F, [fix, patient, wide]), "gate-38-onequeue": (F, [fix, patient, onequeue])}
for name, (ref, edits) in V.items():
    d = out / name
    sh("git", "worktree", "add", "-q", "--detach", str(d), ref)
    for e in edits: e(d)
    sh(sys.executable, str(root / "trial/turns.py"), cwd=d)
    sh("uv", "sync", "--frozen", "--all-packages", "-q", cwd=d)
