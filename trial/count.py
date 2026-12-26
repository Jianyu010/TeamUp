import sys, collections, httpx, time, json
N = collections.Counter(); T = collections.defaultdict(float)
_get = httpx.AsyncClient.get
async def get(self, url, **k):
    t=time.perf_counter(); r = await _get(self, url, **k); N[url]+=1; T[url]+=time.perf_counter()-t
    N["events"]+=len(r.json().get("events",[])); return r
httpx.AsyncClient.get = get
src=open(sys.argv.pop(1), encoding="utf-8").read().replace("dict(kinds)","dict(kinds), dict(N), {k: round(v/N[k]*1e3,1) for k,v in T.items()}")
exec(compile(src,"rate","exec"))
