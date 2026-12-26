"""python trial/rate.py NAME RATE SECONDS, run inside a variant's checkout."""
import asyncio, json, statistics, sys
sys.path.insert(0, ".")
from tests.scenarios import _stack
from tests.scenarios.perf import benchmarks as b
name, rate, seconds = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
async def main():
    ws = _stack.Workspace(prefix="tu-rate-")
    try:
        server = _stack.Server(ws, {"owner": b.KEY}).start()
        await b.np02_level(server, "warm", 10, 2)
        post, fan, ok, kinds, window, counts = await b.np02_level(server, "x", rate, seconds)
        print("RESULT", json.dumps([name, rate, round(ok / window, 1), round(statistics.median(post)), round(max(post)), dict(kinds), round(window, 1), counts]), flush=True)
        server.stop()
    finally:
        ws.close() if hasattr(ws, "close") else None
asyncio.run(main())
