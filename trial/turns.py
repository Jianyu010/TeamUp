import re,sys
p="client/shared/core/src/teamup_core/collaboration.py"; s=open(p,encoding="utf-8").read()
if "_T918" not in s:
    a="                started = monotonic()\n                self._write_turn = (name, started)\n"
    b="                    self._write_turn = None\n                    seconds = monotonic() - started\n"
    assert s.count(a)==1 and s.count(b)==1
    s=s.replace(a,a+"                _t918_in(started)\n").replace(b,b+"                    _t918_out(name, seconds)\n")
    s+='''

_T918 = {"last": 0.0, "idle": 0.0, "n": 0, "held": 0.0, "names": {}, "log": 0.0}


def _t918_in(now):
    t = _T918
    if t["last"]:
        t["idle"] += now - t["last"]


def _t918_out(name, seconds):
    import json, pathlib
    t = _T918
    t["last"] = monotonic(); t["n"] += 1; t["held"] += seconds
    c = t["names"].setdefault(name, [0, 0.0]); c[0] += 1; c[1] += seconds
    if t["n"] % 100 == 0:
        with open(pathlib.Path(__file__).parents[5] / "turns.txt", "a") as f:
            f.write(json.dumps([round(t["last"] - t["log"], 2), t["n"], round(t["idle"], 2), round(t["held"], 2), {k: [v[0], round(v[1] / v[0] * 1e3, 1)] for k, v in t["names"].items()}]) + "\\n")
        t.update(n=0, idle=0.0, held=0.0, names={}, log=t["last"])
'''
    open(p,"w",encoding="utf-8",newline="\n").write(s)
